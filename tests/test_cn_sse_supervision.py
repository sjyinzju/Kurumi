from datetime import date
from io import BytesIO
from types import SimpleNamespace

import pytest

from acquire_cn_sse_supervision import publisher_record, receive_html, receive_pdf
from kurumi.cn_text_sources import Capture


@pytest.mark.parametrize("legacy", (False, True))
def test_recover_pdf_inside_sse_transport_without_retaining_wrapper(legacy):
    marker = b"---------7d930d1a850658"
    start = b"\xe2\x80\x93" + marker if legacy else marker
    stop = b"?" + marker + b"?" if legacy else marker + b"--"
    pdf = b"%PDF-1.4\n" + b"x" * 2800 + b"\n%%EOF\r\n"
    wire = (start + b'\r\nContent-Disposition: form-data; name="file"; filename="official.pdf"\r\n'
            + b"Content-Type: application/octet-stream\r\n\r\n" + pdf + b"\r\n" + stop + b"\r\n")
    output = BytesIO()

    def extract(response):
        for data in response.iter_content(chunk_size=1024):
            output.write(data)
        return {}

    def download(content):
        return SimpleNamespace(iter_content=lambda chunk_size: (content[:1250], content[1250:]))

    result = receive_pdf(SimpleNamespace(pdf_response=extract), download(wire))
    assert output.getvalue() == pdf
    assert result["transport_bytes"] == len(wire)
    with pytest.raises(ValueError, match="invalid_wrapped_pdf_boundary"):
        receive_pdf(SimpleNamespace(pdf_response=extract), download(wire.replace(stop + b"\r\n", b"wrong\r\n")))


def test_pub_date_preserves_later_archive_placement_and_checks_source_code():
    row = dict(docId="4118444_28_10008", channelId="10008", docTitle="公司纪律处分决定",
               stockcode="601618", extSECURITY_CODE="601618", createTime="2016-04-12 13:00:00",
               cmsOpDate="2016-04-12 13:00:00",
               docURL="www.sse.com.cn/disclosure/credibility/supervision/measures/criticism/c/c_20160524_4118444.shtml")
    witness = dict(raw_ref="index.json.gz", raw_hash="hash", retrieved_at="retrieved")
    first, last = date(2016, 1, 1), date(2016, 12, 31)
    assert publisher_record(row, "measures", first, last, witness)["published_raw"] == "2016-05-24"
    assert publisher_record(row | {"extSECURITY_CODE": "601619"}, "measures", first, last, witness) is None
    assert publisher_record(row | {"docURL": "https://other.example/"}, "measures", first, last, witness) is None


def test_sse_html_rejects_a_different_well_formed_title():
    row = dict(title="关于上市公司提供担保的决定", published_raw="2024-06-20")
    content = """<h2>关于其他公司监管措施的决定</h2><div class="article_opt">2024-06-20</div>
                 <div class="allZoom"><p>公司在同日收到交易所发出的正式书面决定。</p></div>"""
    with pytest.raises(ValueError, match="archive_html_identity_or_date_mismatch"):
        receive_html(None, row, {}, content.encode())


@pytest.mark.parametrize(("title", "error"), (("Page Verification", "publisher_javascript_gate"),
                                              ("Not available", "invalid_pdf_response")))
def test_html_returned_as_pdf_is_rejected_before_reading_the_rest(tmp_path, title, error):
    def download(chunk_size):
        yield f"<!DOCTYPE html><html><head><title>{title}</title>".encode()
        raise AssertionError("The collector should stop at the non-PDF response")

    capture = Capture(tmp_path / "capture")
    with pytest.raises(ValueError, match=error):
        capture.pdf_response(SimpleNamespace(iter_content=download))
    assert not capture.texts.root.exists()
