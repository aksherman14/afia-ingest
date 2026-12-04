"""Books: editions by ISBN (Open Library, Google Books), work links, ratings,
published age guidance and content notes. No age or rating is ever invented."""
from __future__ import annotations

import re

from .. import store
from ..config import settings
from ..identifiers import InvalidIdentifier, isbn13_to_10, normalize_isbn
from ..http import NotFound
from ..registry import Ctx, handler

OL = "https://openlibrary.org"


def _edition_type(ed: dict) -> str:
    text = " ".join(str(ed.get(k) or "") for k in ("title", "subtitle", "edition_name", "notes")).lower()
    if ed.get("translation_of") or ed.get("translated_from"):
        return "translation"
    if "abridged" in text and "unabridged" not in text:
        return "abridged"
    if re.search(r"\b(adapted|adaptation|retold|retelling|graphic novel adaptation)\b", text):
        return "adaptation"
    return "standard"


def upsert_work(conn, title: str, authors: list[str], ol_key: str | None, original_language=None) -> int:
    if ol_key:
        row = conn.execute(
            """INSERT INTO book_works (title, authors, ol_work_key, original_language) VALUES (%s,%s,%s,%s)
               ON CONFLICT (ol_work_key) DO UPDATE SET title=EXCLUDED.title,
                   authors=CASE WHEN array_length(EXCLUDED.authors,1) > 0 THEN EXCLUDED.authors ELSE book_works.authors END
               RETURNING id""", (title, authors, ol_key, original_language)).fetchone()
        return row["id"]
    return conn.execute("INSERT INTO book_works (title, authors) VALUES (%s,%s) RETURNING id",
                        (title, authors)).fetchone()["id"]


def ingest_openlibrary(conn, isbn13: str, edition: dict, work: dict | None, author_names: list[str],
                       ratings: dict | None, *, is_fixture=False) -> str:
    url = f"{OL}/isbn/{isbn13}"
    with conn.transaction():
        obs = store.observe(conn, "openlibrary", isbn13, {"edition": edition, "work": work, "ratings": ratings},
                            url=url, is_fixture=is_fixture)
        langs = [l["key"].rsplit("/", 1)[-1] for l in edition.get("languages") or []]
        title = edition.get("title") or (work or {}).get("title") or "Untitled"
        pid, _ = store.get_or_create_product(
            conn, "isbn13", isbn13, kind="book", fields={
                "canonical_name": title, "manufacturer": ", ".join(edition.get("publishers") or []) or None,
                "language": langs[0] if langs else None}, source_id="openlibrary", is_fixture=is_fixture)
        if edition.get("key"):
            store.add_identifier(conn, pid, "ol_edition", edition["key"].rsplit("/", 1)[-1], source_id="openlibrary")
        work_id = None
        wk = (edition.get("works") or [{}])[0].get("key")
        if wk:
            work_id = upsert_work(conn, (work or {}).get("title") or title, author_names, wk.rsplit("/", 1)[-1])
        etype = _edition_type(edition)
        conn.execute(
            """INSERT INTO book_editions (product_id, work_id, work_link_verified, isbn13, isbn10, title, subtitle,
                   authors, contributors, publisher, edition_statement, language, publication_date, format,
                   page_count, series, edition_type)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (product_id) DO UPDATE SET
                 work_id=COALESCE(book_editions.work_id, EXCLUDED.work_id),
                 work_link_verified=book_editions.work_link_verified OR EXCLUDED.work_link_verified,
                 title=EXCLUDED.title, subtitle=COALESCE(EXCLUDED.subtitle, book_editions.subtitle),
                 authors=CASE WHEN array_length(EXCLUDED.authors,1)>0 THEN EXCLUDED.authors ELSE book_editions.authors END,
                 publisher=COALESCE(EXCLUDED.publisher, book_editions.publisher),
                 publication_date=COALESCE(EXCLUDED.publication_date, book_editions.publication_date),
                 format=COALESCE(EXCLUDED.format, book_editions.format),
                 page_count=COALESCE(EXCLUDED.page_count, book_editions.page_count),
                 edition_type=EXCLUDED.edition_type""",
            (pid, work_id, bool(work_id), isbn13, isbn13_to_10(isbn13), title, edition.get("subtitle"),
             author_names, store.Jsonb(edition.get("contributions") or edition.get("contributors") or []),
             ", ".join(edition.get("publishers") or []) or None, edition.get("edition_name"),
             langs[0] if langs else None, edition.get("publish_date"), edition.get("physical_format"),
             edition.get("number_of_pages"), ", ".join(edition.get("series") or []) or None, etype))
        if ratings and (ratings.get("summary") or {}).get("count"):
            s = ratings["summary"]
            conn.execute(
                """INSERT INTO book_ratings (work_id, applies_to, source_id, source_url, rating, scale_max, review_count)
                   VALUES (%s,'work','openlibrary',%s,%s,5,%s)
                   ON CONFLICT (source_id, applies_to, product_id, work_id) DO UPDATE SET
                     rating=EXCLUDED.rating, review_count=EXCLUDED.review_count, retrieved_at=now()""",
                (work_id, f"{OL}{wk}", s.get("average"), s.get("count")))
        store.open_gap(conn, pid, "age_guidance", priority=60)
        store.record_check(conn, pid, "age_guidance", "openlibrary", "no published age guidance field",
                           retry_in_hours=24 * 7)
    return pid


def ingest_google_volume(conn, isbn13: str, vol: dict, *, is_fixture=False) -> str | None:
    info = vol.get("volumeInfo") or {}
    ids = {i.get("identifier") for i in info.get("industryIdentifiers") or []}
    if isbn13 not in ids and isbn13_to_10(isbn13) not in ids:
        return None   # search hit for a different edition
    url = info.get("infoLink") or f"https://books.google.com/books?id={vol.get('id')}"
    with conn.transaction():
        obs = store.observe(conn, "googlebooks", vol.get("id"), {"volumeInfo": {k: info.get(k) for k in (
            "title", "subtitle", "authors", "publisher", "publishedDate", "pageCount", "maturityRating",
            "averageRating", "ratingsCount", "language", "industryIdentifiers")}}, url=url, is_fixture=is_fixture)
        pid, _ = store.get_or_create_product(
            conn, "isbn13", isbn13, kind="book", fields={"canonical_name": info.get("title"),
                                                         "manufacturer": info.get("publisher"),
                                                         "language": info.get("language")},
            source_id="googlebooks", is_fixture=is_fixture)
        store.add_identifier(conn, pid, "gbooks_id", vol["id"], source_id="googlebooks")
        conn.execute(
            """INSERT INTO book_editions (product_id, isbn13, isbn10, title, subtitle, authors, publisher,
                   language, publication_date, page_count)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (product_id) DO UPDATE SET
                 page_count = COALESCE(book_editions.page_count, EXCLUDED.page_count),
                 publisher = COALESCE(book_editions.publisher, EXCLUDED.publisher)""",
            (pid, isbn13, isbn13_to_10(isbn13), info.get("title") or "Untitled", info.get("subtitle"),
             info.get("authors") or [], info.get("publisher"), info.get("language"), info.get("publishedDate"),
             info.get("pageCount")))
        if info.get("ratingsCount"):
            conn.execute(
                """INSERT INTO book_ratings (product_id, applies_to, source_id, source_url, rating, scale_max, review_count)
                   VALUES (%s,'edition','googlebooks',%s,%s,5,%s)
                   ON CONFLICT (source_id, applies_to, product_id, work_id) DO UPDATE SET
                     rating=EXCLUDED.rating, review_count=EXCLUDED.review_count, retrieved_at=now()""",
                (pid, url, info.get("averageRating"), info.get("ratingsCount")))
        if info.get("maturityRating"):
            conn.execute(
                """INSERT INTO book_age_guidance (product_id, applies_to, guidance_type, purpose, original_value,
                       recommender, source_id, source_url)
                   VALUES (%s,'edition','maturity_rating','content_suitability',%s,
                           'Google Books (publisher-supplied maturity rating)','googlebooks',%s)
                   ON CONFLICT DO NOTHING""", (pid, info["maturityRating"], url))
    return pid


@handler("book.isbn")
def h_book_isbn(ctx: Ctx):
    try:
        isbn = normalize_isbn(ctx.payload["isbn"])
    except InvalidIdentifier as e:
        from ..http import PermanentError
        raise PermanentError(str(e))
    try:
        ed = ctx.get_json("openlibrary", f"{OL}/isbn/{isbn}.json")
    except Exception as e:
        if type(e).__name__ != "NotFound":
            raise
        ed = None
    if ed:
        work = names = ratings = None
        wk = (ed.get("works") or [{}])[0].get("key")
        if wk:
            work = ctx.get_json("openlibrary", f"{OL}{wk}.json")
            try:
                ratings = ctx.get_json("openlibrary", f"{OL}{wk}/ratings.json")
            except Exception:
                ratings = None
        names = []
        for a in (ed.get("authors") or (work or {}).get("authors") or []):
            key = a.get("key") or (a.get("author") or {}).get("key")
            if key:
                names.append(ctx.get_json("openlibrary", f"{OL}{key}.json").get("name"))
        ingest_openlibrary(ctx.conn, isbn, ed, work, [n for n in names if n], ratings, is_fixture=ctx.is_fixture)
    params = {"q": f"isbn:{isbn}"}
    if settings.google_books_key:
        params["key"] = settings.google_books_key
    try:
        data = ctx.get_json("googlebooks", "https://www.googleapis.com/books/v1/volumes", params)
        for vol in data.get("items") or []:
            ingest_google_volume(ctx.conn, isbn, vol, is_fixture=ctx.is_fixture)
    except Exception as e:
        if type(e).__name__ not in ("NotFound", "PermanentError"):
            raise


@handler("book.discover")
def h_book_discover(ctx: Ctx):
    subject = ctx.payload.get("subject", "islam")
    page = ctx.payload.get("page", 1)
    try:
        data = ctx.get_json("openlibrary", f"{OL}/search.json",
                            {"subject": subject, "page": page, "limit": 100, "fields": "key,isbn,language"})
    except NotFound:
        data = {}
    n = 0
    for doc in data.get("docs", []):
        for raw in (doc.get("isbn") or [])[:10]:
            try:
                isbn = normalize_isbn(raw)
            except InvalidIdentifier:
                continue
            if ctx.enqueue("book.isbn", f"book.isbn:{isbn}", {"isbn": isbn}, priority="discovery"):
                n += 1
    if data.get("docs") and page < 50:
        ctx.enqueue("book.discover", f"book.discover:{subject}:{page + 1}", {"subject": subject, "page": page + 1})
    store.mark_fetch(ctx.conn, "openlibrary", f"discover:{subject}", ok=True, cursor={"page": page}, items=n)
