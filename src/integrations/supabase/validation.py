import re
from typing import List, Tuple, Set, Dict, Any
from src.integrations.supabase.models import SupabaseStagingDataset
from src.collectors.identity import YAHOO, MSN, declared_article_platforms, platform_for_url
from src.extraction.metadata import normalize_publication_datetime
from src.utils.urls import validate_url

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SupabaseValidator:
    """
    Validator for SupabaseStagingDataset verifying field rules, foreign key constraints,
    and unique index constraints matching public.articles and public.comments schemas.
    """
    _yahoo_adapter = None
    _msn_adapter = None

    @classmethod
    def _get_yahoo_adapter(cls):
        if cls._yahoo_adapter is None:
            from src.collectors.yahoo import YahooAdapter
            cls._yahoo_adapter = YahooAdapter()
        return cls._yahoo_adapter

    @classmethod
    def _get_msn_adapter(cls):
        if cls._msn_adapter is None:
            from src.collectors.msn import MSNAdapter
            cls._msn_adapter = MSNAdapter()
        return cls._msn_adapter


    @classmethod
    def validate_dataset(cls, dataset: SupabaseStagingDataset) -> Tuple[List[str], List[str]]:
        """
        Validates a staging dataset.

        Returns:
            Tuple[List[str], List[str]]: (errors, warnings)
        """
        errors: List[str] = []
        warnings: List[str] = []

        valid_article_ids: Set[int] = {art.id for art in dataset.articles}
        valid_comment_ids: Set[int] = {comm.id for comm in dataset.comments}

        # Safely associate staged articles with source articles before relying on index mapping
        staged_to_source: Dict[int, Any] = {}
        if (
            dataset.source_articles
            and len(dataset.articles) == len(dataset.source_articles)
        ):
            all_associated = True
            for i, staged_art in enumerate(dataset.articles):
                src_art = dataset.source_articles[i]
                title_matches = (staged_art.title or "").strip() == (src_art.title or "").strip()
                body_matches = (staged_art.content or "").strip() == (src_art.article_text or "").strip()
                if title_matches and body_matches:
                    staged_to_source[staged_art.id] = src_art
                else:
                    all_associated = False
                    break
            if not all_associated:
                staged_to_source.clear()

        # 1. Unique index check & URL validation: articles_url_unique_idx
        seen_urls: Dict[str, int] = {}
        for art in dataset.articles:
            if not art.url or not art.url.strip():
                errors.append(f"Article staging_id {art.id} is missing a required non-empty URL.")
            else:
                url_clean = art.url.strip()
                if not validate_url(url_clean):
                    errors.append(f"Article staging_id {art.id} has an invalid URL syntax: '{url_clean}'.")
                elif url_clean in seen_urls:
                    errors.append(
                        f"Duplicate URL '{url_clean}' detected across articles "
                        f"(staging_ids {seen_urls[url_clean]} and {art.id}). Violates articles_url_unique_idx."
                    )
                else:
                    seen_urls[url_clean] = art.id

                # Scope domain check to Yahoo/MSN using existing adapter rules
                src_art = staged_to_source.get(art.id)
                if src_art:
                    declared = declared_article_platforms(src_art)
                    platform = platform_for_url(url_clean)
                    is_yahoo = YAHOO in declared
                    is_msn = MSN in declared

                    if is_yahoo and not cls._get_yahoo_adapter().supports(url_clean):
                        errors.append(
                            f"Article staging_id {art.id} platform '{src_art.platform}' requires a valid Yahoo News URL supported by YahooAdapter, but found '{url_clean}'."
                        )
                    elif is_msn and not cls._get_msn_adapter().supports(url_clean):
                        errors.append(
                            f"Article staging_id {art.id} platform '{src_art.platform}' requires a valid MSN URL supported by MSNAdapter, but found '{url_clean}'."
                        )
                    elif platform and (declared != {platform} or src_art.platform != platform):
                        errors.append(f"Article staging_id {art.id} has conflicting URL, platform, or adapter evidence.")
                    if platform and declared == {platform}:
                        expected = "Yahoo" if platform == YAHOO else "MSN"
                        if (art.source, art.source_type) != (expected, "News"):
                            errors.append(f"Article staging_id {art.id} requires source '{expected}' and source_type 'News'.")

        # 2. Unique index check: articles_content_hash_unique_idx
        seen_hashes: Dict[str, int] = {}
        for art in dataset.articles:
            if art.content_hash:
                chash = art.content_hash.strip()
                if chash in seen_hashes:
                    warnings.append(
                        f"Duplicate content_hash '{chash}' detected across articles "
                        f"(staging_ids {seen_hashes[chash]} and {art.id}). "
                        "The dry run will exclude any conflict with articles_content_hash_unique_idx."
                    )
                else:
                    seen_hashes[chash] = art.id

        # 3. Article body warnings
        for art in dataset.articles:
            if not art.title or not art.title.strip():
                warnings.append(f"Article staging_id {art.id} has no verified headline.")
            if not art.content or not art.content.strip():
                warnings.append(f"Article staging_id {art.id} ('{art.title or art.url}') has empty content.")

        # 4. Comment validation
        for comm in dataset.comments:
            if not comm.text or not comm.text.strip():
                errors.append(f"Comment staging_id {comm.id} (article_id {comm.article_id}) has empty text.")
            
            if comm.article_id not in valid_article_ids:
                errors.append(
                    f"Comment staging_id {comm.id} references non-existent article_id {comm.article_id}."
                )

            if comm.parent_comment_id is not None:
                if comm.parent_comment_id not in valid_comment_ids:
                    errors.append(
                        f"Comment staging_id {comm.id} references non-existent parent_comment_id {comm.parent_comment_id}."
                    )

        # 5. Article-scoped source comment_id duplicate check from original source models
        for src_art in dataset.source_articles:
            seen_source_ids: Set[str] = set()
            
            def check_comment_source_ids(comments_list):
                for comm in comments_list:
                    if comm.comment_id and comm.comment_id.strip():
                        sid = comm.comment_id.strip()
                        if sid in seen_source_ids:
                            warnings.append(
                                f"Duplicate source comment_id '{sid}' detected within article context '{src_art.requested_url}'."
                            )
                        else:
                            seen_source_ids.add(sid)
                    replies = getattr(comm, "replies", None)
                    if replies:
                        check_comment_source_ids(replies)

            if src_art.comments:
                check_comment_source_ids(src_art.comments)

        # 6. Published date format check (DATE NULL: YYYY-MM-DD)
        for art in dataset.articles:
            if art.published_date and art.published_date.strip():
                if not DATE_PATTERN.fullmatch(art.published_date.strip()) or not normalize_publication_datetime(art.published_date):
                    errors.append(
                        f"Article staging_id {art.id} has invalid published_date format '{art.published_date}'. Expected YYYY-MM-DD."
                    )

        for comm in dataset.comments:
            if comm.published_date and comm.published_date.strip():
                if not DATE_PATTERN.match(comm.published_date.strip()):
                    errors.append(
                        f"Comment staging_id {comm.id} has invalid published_date format '{comm.published_date}'. Expected YYYY-MM-DD."
                    )

        return errors, warnings

