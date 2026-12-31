import asyncio
import json

from app.services.crawler import is_safe_public_url, normalize_url, parse_html_content
from app.services.parsers import (
    format_faq_pairs_as_text,
    parse_faq_bytes,
    parse_txt_bytes,
)


def test_url_normalization_and_ssrf_guard():
    assert (
        normalize_url("https://Example.com/docs/intro/?utm_source=x&b=2&a=1#section")
        == "https://example.com/docs/intro?a=1&b=2"
    )
    assert normalize_url("https://example.com/logo.png") is None
    assert normalize_url("mailto:hi@example.com") is None
    assert is_safe_public_url("http://127.0.0.1/admin") is False
    assert is_safe_public_url("http://localhost:8000") is False
    assert is_safe_public_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_safe_public_url("http://10.0.0.5/") is False
    assert is_safe_public_url("http://192.168.1.1/") is False


def test_html_cleaner_strips_nav_footer_scripts_and_collects_links():
    html = """
    <html>
      <head>
        <title>  Acme Pricing  </title>
        <style>.hidden { display:none; }</style>
        <script>console.log("tracking")</script>
      </head>
      <body>
        <nav><a href="/home">Home</a><a href="/faq">FAQ</a></nav>
        <header>Top banner</header>
        <main>
          <h1>Pricing Plans</h1>
          <p>Starter costs $29/month and includes 250k tokens.</p>
          <!-- secret comment -->
          <p>Pro costs $99/month.</p>
        </main>
        <aside>Cookie notice</aside>
        <footer>Copyright 2026 Acme <a href="https://example.com/terms">Terms</a></footer>
      </body>
    </html>
    """
    title, text, links = parse_html_content(html)
    assert title == "Acme Pricing"
    assert "Starter costs $29/month" in text
    assert "Pro costs $99/month." in text
    assert "console.log" not in text
    assert "display:none" not in text
    assert "Copyright 2026" not in text
    assert "Top banner" not in text
    assert "Cookie notice" not in text
    assert "secret comment" not in text
    assert "/home" in links and "/faq" in links


def test_parsers_txt_and_faq_formats():
    assert parse_txt_bytes(b"Hello\x00 World\n") == "Hello World"

    # JSON FAQ
    json_bytes = json.dumps(
        [{"question": "How do I cancel?", "answer": "Cancel anytime in Billing."}]
    ).encode("utf-8")
    pairs_json = parse_faq_bytes(json_bytes, filename="faq.json")
    assert len(pairs_json) == 1
    assert pairs_json[0].question == "How do I cancel?"
    assert "Q: How do I cancel?" in format_faq_pairs_as_text(pairs_json)

    # CSV FAQ
    csv_bytes = b"question,answer\nRefund window?,30 days full refund.\n"
    pairs_csv = parse_faq_bytes(csv_bytes, filename="faqs.csv")
    assert len(pairs_csv) == 1
    assert pairs_csv[0].answer == "30 days full refund."

    # Plain-text FAQ
    txt_bytes = b"Q: Support hours?\nA: Mon-Fri 9am-5pm UTC.\n\nQ: SLA?\nA: 99.9% uptime."
    pairs_txt = parse_faq_bytes(txt_bytes, filename="faq.txt")
    assert len(pairs_txt) == 2
    assert pairs_txt[1].question == "SLA?"


def test_crawler_dedup_and_limits():
    import httpx
    from app.services.crawler import crawl_website

    pages = {
        "https://acme.test/": (
            "<html><title>Home</title><body><p>Welcome home</p>"
            "<a href='/docs'>Docs</a><a href='/docs/'>Docs dup</a>"
            "<a href='https://other.test/escape'>Offsite</a></body></html>"
        ),
        "https://acme.test/docs": (
            "<html><title>Docs</title><body><p>Documentation body text.</p>"
            "<a href='/about'>About</a></body></html>"
        ),
        "https://acme.test/about": (
            "<html><title>About</title><body><p>About Acme.</p></body></html>"
        ),
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url).rstrip("/")
        if url == "https://acme.test":
            url = "https://acme.test/"
        if url in pages:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=pages[url])
        return httpx.Response(404)

    async def run():
        res = await crawl_website(
            "https://acme.test/",
            max_pages=2,
            max_text_mb=1.0,
            block_private_ips=False,
            transport=httpx.MockTransport(handler),
        )
        assert len(res.pages) == 2
        urls = [p.url for p in res.pages]
        assert "https://acme.test/" in urls
        assert "https://acme.test/docs" in urls
        assert "https://other.test/escape" not in urls

    asyncio.run(run())


def test_chunking_grounding_prompt_and_unanswered_marker():
    from app.services.rag import (
        UNANSWERED_MARKER,
        build_rag_system_prompt,
        chunk_text,
        compute_content_hash,
        detect_and_strip_unanswered,
        format_citations,
        normalize_question,
    )

    long_text = " ".join(f"supportword{i}" for i in range(600))
    chunks = chunk_text(long_text, target_tokens=150, overlap_tokens=20)
    assert len(chunks) >= 3
    assert compute_content_hash("Hello   world") == compute_content_hash("Hello world")
    assert normalize_question("What is your REFUND policy?!") == "what is your refund policy"

    prompt = build_rag_system_prompt(
        "Base prompt",
        [
            {
                "document_id": "d1",
                "title": "Refunds",
                "source_url": "https://acme.test/refunds",
                "source_type": "qa_override",
                "content": "30-day money-back guarantee.",
                "score": 0.91,
            }
        ],
    )
    assert UNANSWERED_MARKER in prompt
    assert "qa_override" in prompt
    assert "https://acme.test/refunds" in prompt

    flagged, clean = detect_and_strip_unanswered(
        f"{UNANSWERED_MARKER} I don't know that yet. Please share your email."
    )
    assert flagged is True
    assert UNANSWERED_MARKER not in clean
    assert "email" in clean.lower()

    citations = format_citations(
        [
            {"document_id": "d1", "title": "Refunds", "source_url": "https://acme.test/refunds", "source_type": "website", "score": 0.9},
            {"document_id": "d1", "title": "Refunds", "source_url": "https://acme.test/refunds", "source_type": "website", "score": 0.8},
        ]
    )
    assert len(citations) == 1
