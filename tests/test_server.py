"""Offline tests for the Scopus MCP server (HTTP is mocked with respx)."""

from importlib.metadata import version

import httpx
import pytest
import respx

from scopus_mcp_server import server as s

BASE = "https://api.elsevier.com"


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("SCOPUS_API_KEY", "test-key")
    monkeypatch.delenv("SCOPUS_INST_TOKEN", raising=False)
    s._last_results = []


def entry(**kw):
    base = {
        "dc:title": "A study",
        "prism:publicationName": "Journal of Things",
        "prism:coverDate": "2023-05-01",
        "prism:volume": "12",
        "prism:issueIdentifier": "3",
        "prism:pageRange": "100-110",
        "prism:doi": "10.1000/xyz",
        "citedby-count": "4",
        "eid": "2-s2.0-1",
        "dc:identifier": "SCOPUS_ID:1",
        "subtype": "ar",
        "author": [{"authname": "Smith J."}, {"authname": "Doe A."}],
    }
    base.update(kw)
    return base


# ── Query building ─────────────────────────────────────────────────────────

def test_keyword_search_covers_title_abstract_keywords():
    assert s._build_query("deep learning", "keyword") == "TITLE-ABS-KEY(deep learning)"
    assert s._build_query("x", "indexed_keyword") == "KEY(x)"
    assert s._build_query("AU-ID(1)", "advanced") == "AU-ID(1)"


def test_date_range_uses_current_year(monkeypatch):
    monkeypatch.setattr(s, "_current_year", lambda: 2031)
    assert s._date_range("2024", None) == "2024-2032"
    assert s._date_range(None, "2010") == "1800-2010"
    assert s._date_range("2020", "2022") == "2020-2022"
    assert s._date_range(None, None) is None


# ── Exports ────────────────────────────────────────────────────────────────

def test_ris_types_pages_and_authors():
    ris = s._entries_to_ris([entry(), entry(subtype="cp", **{"prism:pageRange": "5"})])
    first, second = ris.split("\n\n")
    assert "TY  - JOUR" in first
    assert "AU  - Smith, J.\nAU  - Doe, A." in first
    assert "SP  - 100\nEP  - 110" in first
    assert "TY  - CPAPER" in second
    assert "T2  - Journal of Things" in second
    assert "SP  - 5" in second and "EP  -" not in second


def test_ris_omits_abstracts_unless_asked():
    e = entry(**{"dc:description": "Secret abstract."})
    assert "AB  -" not in s._entries_to_ris([e])
    assert "AB  - Secret abstract." in s._entries_to_ris([e], include_abstracts=True)


async def test_export_ris_tool_abstract_flag():
    s._last_results = [entry(**{"dc:description": "Abs."})]
    assert "AB  -" not in await s.scopus_export_ris()
    assert "AB  - Abs." in await s.scopus_export_ris(include_abstracts=True)


def test_ris_falls_back_to_creator():
    e = entry(**{"dc:creator": "Solo B."})
    del e["author"]
    assert "AU  - Solo, B." in s._entries_to_ris([e])


def test_bibtex_unique_keys_escaping_and_types():
    bib = s._entries_to_bibtex([
        entry(**{"dc:title": "R&D at 50% cost_{x}"}),
        entry(),
        entry(subtype="ch", author=[{"authname": "Müller K."}]),
    ])
    assert "@article{Smith2023," in bib
    assert "@article{Smith2023a," in bib
    assert "@incollection{Muller2023," in bib
    assert r"title = {R\&D at 50\% cost\_\{x\}}," in bib
    assert "pages = {100--110}," in bib
    assert "booktitle = {Journal of Things}," in bib
    assert "doi = {10.1000/xyz}," in bib


@pytest.mark.parametrize("raw,expected", [
    ("Kar S.", "Kar, S."),
    ("van der Berg J.A.", "van der Berg, J.A."),
    ("Dupont J.-P.", "Dupont, J.-P."),
    ("Ivanov Yu.", "Ivanov, Yu."),
    ("Zauška ", "Zauška"),
    ("Smith, J.", "Smith, J."),
    ("WHO Collaboration", "WHO Collaboration"),
    ("Acme Inc.", "Acme Inc."),
])
def test_invert_name(raw, expected):
    assert s._invert_name(raw) == expected


def braces_pair_up(text):
    """BibTeX's own count: every brace, whatever stands before it."""
    depth = 0
    for c in text:
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def test_a_brace_without_its_partner_cannot_break_the_bibtex_file():
    # BibTeX counts braces even after a backslash, so "\{" alone left the field open
    for text, written in (
        ("evidence {Ministry, 2004) shows", r"evidence \textbraceleft{}Ministry, 2004) shows"),
        ("a } b", r"a \textbraceright{} b"),
        ("a } b { c", r"a \textbraceright{} b \textbraceleft{} c"),
        ("{a {b} c", r"\textbraceleft{}a \{b\} c"),
        ("a {b} c", r"a \{b\} c"),
    ):
        assert s._bibtex_escape(text) == written
    bib = s._entries_to_bibtex([
        entry(**{"dc:title": "What the evidence {Ministry, 2004) shows"}),
        entry(**{"dc:title": "The next one", "eid": "2-s2.0-2"}),
    ])
    assert r"title = {What the evidence \textbraceleft{}Ministry, 2004) shows}," in bib
    assert braces_pair_up(bib), "every brace in the file has its partner"
    assert bib.count("\n@") == 1


def test_a_doi_is_written_as_it_stands_except_a_brace_without_its_partner():
    # LaTeX packages read a DOI as it is, so "_" and "%" must not gain a backslash
    assert s._bibtex_verbatim("10.1007/978-3-030-12345-6_7") == "10.1007/978-3-030-12345-6_7"
    assert s._bibtex_verbatim("10.1000/a{b}c") == "10.1000/a{b}c"
    # BibTeX counts the braces all the same; one with no partner is written the way a web address writes it
    assert s._bibtex_verbatim("10.1000/a{b") == "10.1000/a%7Bb"
    assert s._bibtex_verbatim("10.1000/a}b{c") == "10.1000/a%7Db%7Bc"
    bib = s._entries_to_bibtex([entry(**{"prism:doi": "10.1000/a{b_c"}), entry(**{"prism:doi": "10.1000/next_one", "eid": "2-s2.0-2"})])
    assert "  doi = {10.1000/a%7Bb_c}," in bib
    assert "  doi = {10.1000/next_one}," in bib
    assert braces_pair_up(bib), "every brace in the file has its partner"


def test_exports_use_last_name_first():
    e = entry(author=[
        {"authname": "Lecun Y.", "surname": "Lecun", "given-name": "Yann", "initials": "Y."},
        {"authname": "Berg J.", "surname": "van der Berg", "given-name": None, "initials": "J."},
        {"authname": "Zauška ", "surname": "Zauška", "given-name": None, "initials": None},
        {"authname": "Food & Drug Agency"},
    ])
    ris = s._entries_to_ris([e])
    assert "AU  - Lecun, Yann\nAU  - van der Berg, J.\nAU  - Zauška\nAU  - Food & Drug Agency" in ris
    # Braces stop BibTeX splitting a name that has no comma
    assert (r"author = {Lecun, Yann and van der Berg, J. and {Zauška} and {Food \& Drug Agency}},"
            in s._entries_to_bibtex([e]))


@pytest.mark.parametrize("isbn,expected", [
    ([{"@_fa": "true", "$": "[9780323443975, 9780323444903]"}], "9780323443975"),
    ([{"@_fa": "true", "$": "[9780323443975]"}], "9780323443975"),
    ([{"$": "080442957X"}], "080442957X"),
    ("978-0-323-44397-5", "978-0-323-44397-5"),
    ([], ""),
    (None, ""),
])
def test_first_isbn(isbn, expected):
    assert s._first_isbn({"prism:isbn": isbn}) == expected


def test_ris_serial_number_is_a_bare_isbn_or_issn():
    book = entry(subtype="bk", **{
        "prism:isbn": [{"@_fa": "true", "$": "[9780323443975, 9780323444903]"}],
        "prism:issn": "12345678"})
    assert "SN  - 9780323443975\n" in s._entries_to_ris([book])
    assert "SN  - 12345678\n" in s._entries_to_ris([entry(**{"prism:issn": "12345678"})])


def test_exports_drop_formatting_tags_and_line_breaks():
    e = entry(**{
        "dc:title": "CO<inf>2</inf> and Ca<sup>2+</sup> when p<0.05 and n>3",
        "dc:description": "Line one.\nER  - \nLine <inf>two</inf>.",
    })
    ris = s._entries_to_ris([e], include_abstracts=True)
    assert "TI  - CO2 and Ca2+ when p<0.05 and n>3\n" in ris
    assert "AB  - Line one. ER - Line two.\n" in ris
    assert ris.count("\nER  - ") == 1
    assert "title = {CO2 and Ca2+ when p<0.05 and n>3}," in s._entries_to_bibtex([e])


def test_error_entries_are_skipped():
    assert s._entries_to_text([{"error": "Result set was empty"}]) == "No results found."
    assert s._entries_to_ris([{"error": "x"}]) == ""


# ── HTTP behaviour ─────────────────────────────────────────────────────────

async def test_missing_key_gives_clear_message(monkeypatch):
    monkeypatch.delenv("SCOPUS_API_KEY")
    out = await s.scopus_search("x")
    assert "SCOPUS_API_KEY is not set" in out


@respx.mock
async def test_search_uses_header_complete_view_and_no_key_in_url():
    route = respx.get(f"{BASE}/content/search/scopus").mock(
        return_value=httpx.Response(200, json={"search-results": {
            "opensearch:totalResults": "1", "entry": [entry()]}})
    )
    out = await s.scopus_search("cats", count=50)
    req = route.calls.last.request
    assert req.headers["X-ELS-APIKey"] == "test-key"
    assert "apiKey" not in str(req.url) and "test-key" not in str(req.url)
    assert req.url.params["view"] == "COMPLETE"
    assert req.url.params["count"] == "25"
    assert req.url.params["query"] == "TITLE-ABS-KEY(cats)"
    assert req.url.params["sort"] == "relevancy"
    assert "Smith J.; Doe A." in out
    assert len(s._last_results) == 1


@respx.mock
async def test_search_falls_back_to_standard_view():
    def handler(request):
        if request.url.params["view"] == "COMPLETE":
            return httpx.Response(401, text="not entitled")
        return httpx.Response(200, json={"search-results": {
            "opensearch:totalResults": "1", "entry": [entry()]}})
    respx.get(f"{BASE}/content/search/scopus").mock(side_effect=handler)
    out = await s.scopus_search("cats")
    assert "not entitled to the COMPLETE view" in out


@respx.mock
async def test_abstract_requests_full_view_then_meta_abs():
    views = []

    def handler(request):
        views.append(request.url.params["view"])
        if request.url.params["view"] == "FULL":
            return httpx.Response(403)
        return httpx.Response(200, json={"abstracts-retrieval-response": {
            "coredata": {"dc:title": "T", "dc:description": "The abstract."},
            "authors": {"author": {"ce:surname": "Smith", "ce:given-name": "Jo"}},
            "authkeywords": {"author-keyword": [{"$": "cats"}, {"$": "dogs"}]},
        }})
    respx.get(f"{BASE}/content/abstract/scopus_id/123").mock(side_effect=handler)
    out = await s.scopus_abstract("SCOPUS_ID:123")
    assert views == ["FULL", "META_ABS"]
    assert "The abstract." in out
    assert "Authors: Smith, Jo" in out
    assert "Keywords: cats, dogs" in out


def author_search_payload(*ids, total=None):
    return {"search-results": {
        "opensearch:totalResults": str(total or len(ids)),
        "opensearch:startIndex": "0",
        "entry": [{
            "dc:identifier": f"AUTHOR_ID:{i}",
            "preferred-name": {"surname": "Smith", "given-name": "Jo"},
            "document-count": "10",
        } for i in ids]}}


def metrics_record(aid, h):
    return {"h-index": str(h), "coredata": {
        "dc:identifier": f"AUTHOR_ID:{aid}", "citation-count": "300", "cited-by-count": "250"}}


@respx.mock
async def test_author_metrics_multi_id_request():
    respx.get(f"{BASE}/content/search/author").mock(
        return_value=httpx.Response(200, json=author_search_payload("42", "43")))
    route = respx.get(f"{BASE}/content/author").mock(return_value=httpx.Response(200, json={
        "author-retrieval-response-list": {"author-retrieval-response": [
            metrics_record("42", 7), metrics_record("43", 9)]}}))
    out = await s.scopus_author("Smith")
    params = route.calls.last.request.url.params
    assert params["author_id"] == "42,43" and params["view"] == "METRICS"
    assert "h-index: 7" in out and "h-index: 9" in out
    assert "Total citations: 300" in out
    assert "unavailable" not in out


@respx.mock
async def test_author_metrics_fall_back_to_single_requests():
    respx.get(f"{BASE}/content/search/author").mock(
        return_value=httpx.Response(200, json=author_search_payload("42")))
    respx.get(f"{BASE}/content/author").mock(return_value=httpx.Response(400))
    respx.get(f"{BASE}/content/author/author_id/42").mock(return_value=httpx.Response(200, json={
        "author-retrieval-response": [metrics_record("42", 5)]}))
    out = await s.scopus_author("Smith")
    assert "h-index: 5" in out


@respx.mock
async def test_author_metrics_failure_is_explained():
    respx.get(f"{BASE}/content/search/author").mock(
        return_value=httpx.Response(200, json=author_search_payload("42")))
    respx.get(f"{BASE}/content/author").mock(return_value=httpx.Response(401))
    respx.get(f"{BASE}/content/author/author_id/42").mock(return_value=httpx.Response(401))
    out = await s.scopus_author("Smith")
    assert "Author ID: 42" in out and "h-index:" not in out
    assert "h-index and citation counts are unavailable" in out
    assert "HTTP 401" in out


@respx.mock
@pytest.mark.parametrize("response,requests,reason", [
    (httpx.Response(401), 1, "HTTP 401"),
    (httpx.Response(429, headers={"X-ELS-Status": "QUOTA_EXCEEDED"}), 1, "quota exhausted"),
    (httpx.Response(429), 1 + s.THROTTLE_RETRIES, "too many per second"),
    (httpx.Response(503), 1, "503"),
])
async def test_refused_metrics_are_not_retried_per_author(monkeypatch, response, requests, reason):
    monkeypatch.setattr(s, "THROTTLE_BACKOFF", 0)
    respx.get(f"{BASE}/content/search/author").mock(
        return_value=httpx.Response(200, json=author_search_payload(*map(str, range(25)))))
    route = respx.route(path__startswith="/content/author").mock(return_value=response)
    out = await s.scopus_author("Smith")
    assert route.call_count == requests
    assert "unavailable: " in out and reason in out
    assert "Author ID: 24" in out


@respx.mock
async def test_metrics_fallback_stops_when_refused_but_keeps_what_it_has():
    respx.get(f"{BASE}/content/search/author").mock(
        return_value=httpx.Response(200, json=author_search_payload(*map(str, range(25)))))
    respx.get(f"{BASE}/content/author").mock(return_value=httpx.Response(400))
    single = respx.route(path__startswith="/content/author/author_id/")

    def handler(request):
        aid = request.url.path.rsplit("/", 1)[1]
        if aid == "2":
            return httpx.Response(200, json={"author-retrieval-response": [metrics_record(aid, 9)]})
        return httpx.Response(403)
    single.mock(side_effect=handler)
    out = await s.scopus_author("Smith")
    assert single.call_count == s.METRICS_FALLBACK_BATCH
    assert "h-index: 9" in out
    assert "unavailable for some authors" in out


@respx.mock
async def test_author_search_first_name_paging_and_total():
    route = respx.get(f"{BASE}/content/search/author").mock(
        return_value=httpx.Response(200, json=author_search_payload(*map(str, range(25)), total=80)))
    respx.get(f"{BASE}/content/author").mock(return_value=httpx.Response(400))
    respx.route(path__startswith="/content/author/author_id/").mock(return_value=httpx.Response(404))
    out = await s.scopus_author("Smith", affiliation="Northwestern", first_name="J", start=25)
    params = route.calls.last.request.url.params
    assert params["query"] == "AUTHLAST(Smith) AND AUTHFIRST(J) AND AFFIL(Northwestern)"
    assert params["count"] == "25" and params["start"] == "25"
    assert "80 total results" in out
    assert "past as well as current affiliations" in out


# ── Follow-up: identifiers, paging, rate limits ────────────────────────────

@pytest.mark.parametrize("ident,path", [
    ("85142567890", "/content/abstract/scopus_id/85142567890"),
    ("SCOPUS_ID:85142567890", "/content/abstract/scopus_id/85142567890"),
    ("2-s2.0-85142567890", "/content/abstract/eid/2-s2.0-85142567890"),
    ("10.1016/j.cell.2023.01.001", "/content/abstract/doi/10.1016/j.cell.2023.01.001"),
    ("https://doi.org/10.1000/a(b)", "/content/abstract/doi/10.1000/a%28b%29"),
    ("doi:10.1000/xyz", "/content/abstract/doi/10.1000/xyz"),
    ("pmid:36754049", "/content/abstract/pubmed_id/36754049"),
])
def test_abstract_path(ident, path):
    assert s._abstract_path(ident) == path


@respx.mock
async def test_abstract_by_doi():
    route = respx.get(f"{BASE}/content/abstract/doi/10.1000/xyz").mock(
        return_value=httpx.Response(200, json={"abstracts-retrieval-response": {
            "coredata": {"dc:title": "By DOI", "dc:description": "Abs."}}}))
    out = await s.scopus_abstract("https://doi.org/10.1000/xyz")
    assert route.called and "By DOI" in out


def search_payload(total, start, n):
    return {"search-results": {
        "opensearch:totalResults": str(total),
        "opensearch:startIndex": str(start),
        "entry": [entry(**{"dc:title": f"Paper {start + i + 1}"}) for i in range(n)],
    }}


@respx.mock
async def test_paging_sends_start_and_numbers_results():
    route = respx.get(f"{BASE}/content/search/scopus").mock(
        return_value=httpx.Response(200, json=search_payload(60, 25, 25)))
    out = await s.scopus_search("cats", start=25)
    assert route.calls.last.request.url.params["start"] == "25"
    assert "60 total results, showing 26–50" in out
    assert "call again with start=50" in out
    assert "26. Paper 26" in out


@respx.mock
async def test_last_page_has_no_more_hint():
    respx.get(f"{BASE}/content/search/scopus").mock(
        return_value=httpx.Response(200, json=search_payload(30, 25, 5)))
    out = await s.scopus_search("cats", start=25)
    assert "showing 26–30" in out and "call again" not in out


@respx.mock
async def test_start_is_capped_at_scopus_limit():
    route = respx.get(f"{BASE}/content/search/scopus").mock(
        return_value=httpx.Response(200, json=search_payload(9000, 4975, 25)))
    out = await s.scopus_search("cats", start=8000)
    assert route.calls.last.request.url.params["start"] == "4975"
    assert "first 5,000 results" in out


@respx.mock
async def test_throttling_is_retried(monkeypatch):
    monkeypatch.setattr(s, "THROTTLE_BACKOFF", 0)
    responses = iter([
        httpx.Response(429, headers={"X-RateLimit-Remaining": "100"}),
        httpx.Response(200, json=search_payload(1, 0, 1)),
    ])
    route = respx.get(f"{BASE}/content/search/scopus").mock(side_effect=lambda r: next(responses))
    out = await s.scopus_search("cats")
    assert route.call_count == 2 and "Paper 1" in out


@respx.mock
async def test_quota_exhausted_is_reported_without_retry(monkeypatch):
    monkeypatch.setattr(s, "THROTTLE_BACKOFF", 0)
    route = respx.get(f"{BASE}/content/search/scopus").mock(return_value=httpx.Response(
        429, headers={"X-ELS-Status": "QUOTA_EXCEEDED - Quota Exceeded",
                      "X-RateLimit-Reset": "1800000000"}))
    out = await s.scopus_search("cats")
    assert route.call_count == 1
    assert "quota exhausted" in out and "2027-01-15 08:00 UTC" in out


@respx.mock
async def test_quota_tool_reports_last_headers(monkeypatch):
    monkeypatch.setattr(s, "_quota", {})
    assert "No quota information" in await s.scopus_quota()
    respx.get(f"{BASE}/content/search/scopus").mock(return_value=httpx.Response(
        200, json=search_payload(1, 0, 1),
        headers={"X-RateLimit-Limit": "20000", "X-RateLimit-Remaining": "19990",
                 "X-RateLimit-Reset": "1800000000"}))
    await s.scopus_search("cats")
    out = await s.scopus_quota()
    assert "Scopus Search: 19990 of 20000 requests left, resets 2027-01-15 08:00 UTC" in out


# ── Errors, options and server details ─────────────────────────────────────

@respx.mock
@pytest.mark.parametrize("tool,args", [
    ("scopus_search", ("dogs",)),
    ("scopus_author_papers", ("42",)),
])
async def test_failed_search_leaves_nothing_to_export(tool, args):
    s._last_results = [entry()]
    respx.get(f"{BASE}/content/search/scopus").mock(return_value=httpx.Response(400))
    assert "400" in await getattr(s, tool)(*args)
    assert await s.scopus_export_ris() == "No results to export. Run a search first."
    assert await s.scopus_export_bibtex() == "No results to export. Run a search first."


@respx.mock
@pytest.mark.parametrize("error,expected", [
    (httpx.ReadTimeout(""), "did not respond within 30 seconds"),
    (httpx.ConnectError(""), "Could not reach Scopus (ConnectError)"),
])
async def test_network_errors_are_explained(error, expected):
    respx.get(f"{BASE}/content/search/scopus").mock(side_effect=error)
    assert expected in await s.scopus_search("cats")


@respx.mock
@pytest.mark.parametrize("response,expected", [
    (httpx.Response(401, json={"service-error": {"status": {
        "statusCode": "AUTHORIZATION_ERROR", "statusText": "Not authorized to access the view"}}}),
     "(HTTP 401): Not authorized to access the view. This may need institutional access"),
    (httpx.Response(401, json={"error-response": {
        "error-code": "APIKEY_INVALID", "error-message": "The provided apiKey is invalid."}}),
     "does not recognize this API key"),
    (httpx.Response(403, text="<html>"), "(HTTP 403). This may need institutional access"),
    (httpx.Response(403, json=["odd"]), "(HTTP 403). This may need institutional access"),
])
async def test_access_errors_are_explained(response, expected):
    respx.route(path__startswith="/content/abstract/").mock(return_value=response)
    assert expected in await s.scopus_abstract("123")


@respx.mock
@pytest.mark.parametrize("answer", [
    {"text": "<html>Please sign in</html>"},
    {"text": ""},
    {"text": '{"search-results": {'},
    {"json": []},
    {"json": {}},
    {"json": {"search-results": None, "abstracts-retrieval-response": None}},
])
@pytest.mark.parametrize("tool,args", [
    ("scopus_search", ("cats",)),
    ("scopus_abstract", ("123",)),
    ("scopus_author", ("Smith",)),
    ("scopus_author_papers", ("123",)),
])
async def test_an_unreadable_answer_is_not_no_results(tool, args, answer):
    respx.route(host="api.elsevier.com").mock(return_value=httpx.Response(200, **answer))
    text = await getattr(s, tool)(*args)
    assert text.startswith("Scopus sent an answer that could not be read. Try again shortly.")


@respx.mock
async def test_unreadable_metrics_do_not_hide_the_authors():
    respx.get(f"{BASE}/content/search/author").mock(return_value=httpx.Response(200, json={
        "search-results": {"opensearch:totalResults": "1", "entry": [
            {"dc:identifier": "AUTHOR_ID:1", "preferred-name": {"surname": "Smith", "given-name": "Jane"}}]}}))
    respx.get(f"{BASE}/content/author").mock(return_value=httpx.Response(200, text="<html>"))
    text = await s.scopus_author("Smith")
    assert "1. Smith, Jane" in text
    assert "citation counts are unavailable: Scopus sent an answer that could not be read." in text


@respx.mock
async def test_an_empty_result_is_still_no_results():
    respx.get(f"{BASE}/content/search/scopus").mock(return_value=httpx.Response(200, json={
        "search-results": {"opensearch:totalResults": "0", "entry": [{"error": "Result set was empty"}]}}))
    assert "0 total results, none on this page" in await s.scopus_search("zzzz")


@respx.mock
@pytest.mark.parametrize("response,expected", [
    (httpx.Response(503, text="<html>Down</html>"),
     "Scopus had a problem of its own (HTTP 503). Try again shortly."),
    (httpx.Response(400, text="<html>Bad request</html>"), "Scopus API error: HTTP 400."),
    (httpx.Response(400, text="Error translating query"), "Scopus API error: 400 — Error translating query"),
])
async def test_other_http_errors_are_explained_without_a_web_page(response, expected):
    respx.get(f"{BASE}/content/search/scopus").mock(return_value=response)
    assert await s.scopus_search("cats") == expected


@respx.mock
@pytest.mark.parametrize("option", [{"search_type": "titel"}, {"sort": "newest"}])
async def test_unknown_options_are_refused(option):
    route = respx.get(f"{BASE}/content/search/scopus")
    try:
        message = str(await s.mcp.call_tool("scopus_search", {"query": "cats", **option}))
    except Exception as e:  # both SDK lines raise when called directly
        message = str(e)
    assert next(iter(option)) in message and "Input should be" in message
    assert not route.called


def test_server_reports_its_own_version():
    server = getattr(s.mcp, "_lowlevel_server", None) or s.mcp._mcp_server
    assert server.version == version("scopus-mcp-server")
