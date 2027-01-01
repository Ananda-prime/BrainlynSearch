"""
Self-contained eCourts CNR scraper.
Uses Playwright + ddddocr (lazy-loaded) + pypdf.
Extracts complete case metadata, Case History, FIR Details, and saves
all Interim Orders & Final Orders / Judgements PDFs to disk for download links.
"""

import io
import re
import time
import random
import logging
from datetime import datetime
from typing import Optional

from playwright.sync_api import sync_playwright
from pypdf import PdfReader

from .config import ECOURTS_URL, MAX_CAPTCHA_ATTEMPTS, HEADLESS, LOGS_DIR, DOCUMENTS_DIR

logger = logging.getLogger(__name__)

_ocr_engine = None


def _get_ocr():
    """Lazy-initialize ddddocr so importing this module does not slow down app startup."""
    global _ocr_engine
    if _ocr_engine is None:
        import ddddocr
        logger.info("Initializing OCR Engine (ddddocr)...")
        _ocr_engine = ddddocr.DdddOcr(show_ad=False)
    return _ocr_engine


def parse_case_text(text: str) -> dict:
    """Parse raw text from the eCourts case details page into structured dict."""
    data = {}
    text = text.replace("\r\n", "\n")

    court_match = re.search(r"Back\n+(.*?)\n+Case Details", text)
    if court_match:
        data["court_name"] = court_match.group(1).strip()
    else:
        court_match = re.search(r"\n+(.*?)\n+Case Details", text)
        if court_match:
            data["court_name"] = court_match.group(1).strip()

    case_type = re.search(r"Case Type\t(.*?)\n", text)
    if case_type:
        data["case_type"] = case_type.group(1).strip()

    filing_info = re.search(r"Filing Number\t(.*?)\tFiling Date\t(.*?)\n", text)
    if filing_info:
        data["filing_number"] = filing_info.group(1).strip()
        data["filing_date"] = filing_info.group(2).strip()

    reg_info = re.search(r"Registration Number\t(.*?)\tRegistration Date\t(.*?)\n", text)
    if reg_info:
        data["registration_number"] = reg_info.group(1).strip()
        data["registration_date"] = reg_info.group(2).strip()

    efiling_info = re.search(r"e-Filing Number\t(.*?)\te-Filing Date\t(.*?)\n", text)
    if efiling_info:
        data["efiling_number"] = efiling_info.group(1).strip()
        data["efiling_date"] = efiling_info.group(2).strip()

    cnr_info = re.search(r"CNR Number\t(.*?)(?:\t|\n)", text)
    if cnr_info:
        data["cnr_number"] = cnr_info.group(1).split("(")[0].strip()

    first_hearing = re.search(r"First Hearing Date\t(.*?)\n", text)
    if first_hearing:
        data["first_hearing_date"] = first_hearing.group(1).strip()

    next_hearing = re.search(r"Next Hearing Date\t(.*?)\n", text)
    if next_hearing:
        data["next_hearing_date"] = next_hearing.group(1).strip()

    decision_date = re.search(r"Decision Date\t(.*?)\n", text)
    if decision_date:
        data["decision_date"] = decision_date.group(1).strip()

    case_status_match = re.search(r"Case Status\t(.*?)\n", text)
    if case_status_match:
        data["case_status"] = case_status_match.group(1).strip()

    disposal_match = re.search(r"Nature of Disposal\t(.*?)\n", text)
    if disposal_match:
        data["nature_of_disposal"] = disposal_match.group(1).strip()

    case_stage = re.search(r"Case Stage\t(.*?)\n", text)
    if case_stage:
        data["case_stage"] = case_stage.group(1).strip()

    judge_info = re.search(r"Court Number and Judge\t(.*?)\n", text)
    if judge_info:
        data["court_and_judge"] = judge_info.group(1).strip()

    petitioner_section = re.search(
        r"Petitioner and Advocate\n([\s\S]*?)\n+Respondent and Advocate",
        text,
    )
    if petitioner_section:
        lines = petitioner_section.group(1).strip().split("\n")
        data["petitioners"] = [line.strip() for line in lines if line.strip()]

    respondent_section = re.search(
        r"Respondent and Advocate\n([\s\S]*?)\n+(?:Acts\n|FIR Details\n|Subordinate Court|Case History\n|Interim Orders\n|Final Orders|About Us)",
        text,
    )
    if respondent_section:
        lines = respondent_section.group(1).strip().split("\n")
        data["respondents"] = [line.strip() for line in lines if line.strip()]

    acts_section = re.search(
        r"Acts\nUnder Act\(s\)\tUnder Section\(s\)\n([\s\S]*?)\n+(?:FIR Details\n|Subordinate Court|Case History\n|Interim Orders\n|Final Orders|About Us)",
        text,
    )
    if acts_section:
        lines = acts_section.group(1).strip().split("\n")
        data["acts"] = [line.strip() for line in lines if line.strip()]

    fir_section = re.search(
        r"FIR Details\n([\s\S]*?)\n+(?:Subordinate Court|Case History\n|Interim Orders\n|Final Orders|About Us)",
        text,
    )
    if fir_section:
        fir_data = {}
        for line in fir_section.group(1).strip().split("\n"):
            parts = [p.strip() for p in line.split("\t") if p.strip()]
            if len(parts) >= 2:
                fir_data[parts[0]] = parts[1]
        if fir_data:
            data["fir_details"] = fir_data

    history_section = re.search(
        r"Case History\nJudge\tBusiness on Date\tHearing Date\tPurpose of Hearing\n([\s\S]*?)(?:\n\n|\nInterim Orders|\nFinal Orders|\nAbout Us|$)",
        text,
    )
    if history_section:
        history_rows = []
        for line in history_section.group(1).strip().split("\n"):
            if not line.strip():
                continue
            cols = [c.strip() for c in line.split("\t")]
            if len(cols) >= 4:
                history_rows.append({
                    "judge": cols[0],
                    "business_on_date": cols[1],
                    "hearing_date": cols[2],
                    "purpose_of_hearing": cols[3],
                })
        if history_rows:
            data["case_history"] = history_rows

    return data


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return cleaned or "document"


def scrape_case(cnr_number: str, headless: Optional[bool] = None, save_pdfs: bool = True) -> dict:
    """
    Navigate to eCourts, solve CAPTCHA, extract complete case details,
    and save all Interim & Final Order PDFs to disk.
    """
    if headless is None:
        headless = HEADLESS

    ocr = _get_ocr()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    result = {
        "success": False,
        "error": None,
        "cnr": cnr_number,
        "timestamp": timestamp,
        "parsed_data": {},
        "pdf_texts": [],
        "documents": [],
    }

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                headless=headless,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                ],
            )
        except Exception as e:
            result["error"] = f"Browser launch error: {str(e)}"
            logger.error(result["error"])
            return result

        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        try:
            page.goto(ECOURTS_URL, wait_until="load", timeout=60000)
            page.wait_for_timeout(3000)
        except Exception as e:
            result["error"] = f"Navigation error: {str(e)}"
            logger.error(result["error"])
            browser.close()
            return result

        success = False
        for attempt in range(1, MAX_CAPTCHA_ATTEMPTS + 1):
            logger.info(f"[{cnr_number}] CAPTCHA attempt {attempt}/{MAX_CAPTCHA_ATTEMPTS}")

            modal_locator = page.locator("#validateError")
            if modal_locator.is_visible():
                modal_text = modal_locator.inner_text()
                if any(k in modal_text.lower() for k in ["not found", "no record", "invalid cnr"]):
                    result["error"] = f"Case not found: {modal_text.strip()}"
                    break
                for close_sel in ["#validateError button", "#validateError .btn-close", "#validateError .btn", "#validateError a"]:
                    try:
                        btn = page.locator(close_sel)
                        if btn.is_visible():
                            btn.click()
                            break
                    except Exception:
                        continue
                page.wait_for_timeout(1000)

            captcha_locator = page.locator("#captcha_image")
            if not captcha_locator.is_visible():
                page.reload()
                page.wait_for_timeout(3000)
                continue

            captcha_bytes = captcha_locator.screenshot()
            captcha_text = ocr.classification(captcha_bytes).strip()

            time.sleep(random.uniform(0.6, 1.4))
            page.fill("#cino", cnr_number)
            time.sleep(random.uniform(0.4, 0.8))
            page.fill("#fcaptcha_code", captcha_text)
            time.sleep(random.uniform(0.4, 1.0))

            dialog_triggered = False

            def handle_dialog(dialog):
                nonlocal dialog_triggered
                dialog_triggered = True
                dialog.dismiss()

            page.on("dialog", handle_dialog)
            page.click("#searchbtn")
            page.wait_for_timeout(5000)
            page.remove_listener("dialog", handle_dialog)

            if dialog_triggered:
                page.reload()
                page.wait_for_timeout(3000)
                continue

            modal_locator = page.locator("#validateError")
            if modal_locator.is_visible():
                modal_text = modal_locator.inner_text()
                if any(k in modal_text.lower() for k in ["not found", "no record", "invalid cnr"]):
                    result["error"] = f"Case not found: {modal_text.strip()}"
                    break

                for close_sel in ["#validateError button", "#validateError .btn-close", "#validateError .btn", "#validateError a"]:
                    try:
                        btn = page.locator(close_sel)
                        if btn.is_visible():
                            btn.click()
                            break
                    except Exception:
                        continue
                page.wait_for_timeout(1000)

                refresh_clicked = False
                for selector in [
                    "a[onclick*='Captcha']",
                    "a[onclick*='captcha']",
                    "img[onclick*='Captcha']",
                    "img[onclick*='captcha']",
                    "a:has(i.bi-arrow-clockwise)",
                    "a:has(i.fa-sync)",
                    "a:has(i.fa-refresh)",
                    ".refresh-icon",
                ]:
                    try:
                        loc = page.locator(selector)
                        if loc.is_visible():
                            loc.click()
                            refresh_clicked = True
                            break
                    except Exception:
                        continue

                if refresh_clicked:
                    page.wait_for_timeout(2000)
                else:
                    page.reload()
                    page.wait_for_timeout(3000)
            else:
                content = page.locator("body").inner_text()
                if any(kw in content for kw in ["Case Details", "Petitioner", "Respondent", "History", "Record"]):
                    success = True
                    break
                page.reload()
                page.wait_for_timeout(3000)

        if success:
            body_text = page.locator("body").inner_text()
            result["success"] = True
            result["parsed_data"] = parse_case_text(body_text)

            # Extract all Interim Orders & Final Orders / Judgements PDFs
            links_data = []
            try:
                links_data = page.evaluate("""
                    () => {
                        const tables = Array.from(document.querySelectorAll('table.order_table'));
                        const headings = Array.from(document.querySelectorAll('h2, h3, h4'));
                        const results = [];

                        tables.forEach((table, tableIdx) => {
                            let docType = 'Order / Judgement';
                            for (let i = headings.length - 1; i >= 0; i--) {
                                const h = headings[i];
                                if (h.compareDocumentPosition(table) & 4) {
                                    const txt = h.textContent.trim();
                                    if (txt) {
                                        docType = txt;
                                        break;
                                    }
                                }
                            }

                            const rows = Array.from(table.querySelectorAll('tr')).slice(1);
                            let linkIdxInTable = 0;
                            rows.forEach((row) => {
                                const cells = row.querySelectorAll('td');
                                if (cells.length >= 3) {
                                    const order_num = cells[0].innerText.trim();
                                    const order_date = cells[1].innerText.trim();
                                    const link = cells[2].querySelector('a');
                                    if (link) {
                                        results.push({
                                            table_index: tableIdx,
                                            link_index: linkIdxInTable,
                                            doc_type: docType,
                                            order_number: order_num,
                                            order_date: order_date,
                                            order_details: link.innerText.trim()
                                        });
                                        linkIdxInTable += 1;
                                    }
                                }
                            });
                        });
                        return results;
                    }
                """)
            except Exception as e:
                logger.warning(f"Error parsing order links: {e}")

            cnr_doc_dir = DOCUMENTS_DIR / cnr_number
            if save_pdfs and links_data:
                cnr_doc_dir.mkdir(parents=True, exist_ok=True)

            for idx, item in enumerate(links_data):
                try:
                    page.evaluate("const body = document.querySelector('#modal_order_body'); if (body) body.innerHTML = '';")
                    page.evaluate("""
                        ({tableIndex, linkIndex}) => {
                            const tables = Array.from(document.querySelectorAll('table.order_table'));
                            const table = tables[tableIndex];
                            if (table) {
                                const links = Array.from(table.querySelectorAll('a'));
                                if (links[linkIndex]) links[linkIndex].click();
                            }
                        }
                    """, {"tableIndex": item["table_index"], "linkIndex": item["link_index"]})

                    page.wait_for_selector("#modalOders", state="visible", timeout=15000)
                    page.wait_for_selector(
                        "#modal_order_body object, #modal_order_body embed, #modal_order_body iframe",
                        state="attached",
                        timeout=15000,
                    )
                    page.wait_for_timeout(2000)

                    pdf_path_rel = page.evaluate("""
                        () => {
                            const obj = document.querySelector('#modal_order_body object');
                            if (obj && obj.getAttribute('data')) return obj.getAttribute('data');
                            const embed = document.querySelector('#modal_order_body embed');
                            if (embed && embed.getAttribute('src')) return embed.getAttribute('src');
                            const iframe = document.querySelector('#modal_order_body iframe');
                            if (iframe && iframe.getAttribute('src')) return iframe.getAttribute('src');
                            return null;
                        }
                    """)

                    if pdf_path_rel:
                        base_page_url = page.url.split("?")[0]
                        if not base_page_url.endswith("/"):
                            base_page_url = "/".join(base_page_url.split("/")[:-1]) + "/"
                        pdf_abs_url = base_page_url + pdf_path_rel if not pdf_path_rel.startswith("http") else pdf_path_rel

                        pdf_response = page.request.get(pdf_abs_url)
                        if pdf_response.ok:
                            pdf_bytes = pdf_response.body()
                            pdf_text = ""
                            try:
                                reader = PdfReader(io.BytesIO(pdf_bytes))
                                pdf_text = "\n".join(p_obj.extract_text() or "" for p_obj in reader.pages)
                            except Exception as pdf_err:
                                logger.warning(f"Error extracting text from PDF {idx + 1}: {pdf_err}")

                            result["pdf_texts"].append({
                                "doc_type": item["doc_type"],
                                "order_number": item["order_number"],
                                "order_date": item["order_date"],
                                "order_details": item["order_details"],
                                "text": pdf_text,
                            })

                            if save_pdfs and pdf_bytes:
                                raw_name = f"{cnr_number}_{idx + 1}_{item['order_date']}_{item['order_details']}"
                                filename = f"{_safe_filename(raw_name)}.pdf"
                                file_path = cnr_doc_dir / filename
                                with open(file_path, "wb") as pdf_file:
                                    pdf_file.write(pdf_bytes)
                                result["documents"].append({
                                    "doc_type": item["doc_type"],
                                    "order_number": item["order_number"],
                                    "order_date": item["order_date"],
                                    "title": item["order_details"] or f"Order {item['order_number']}",
                                    "filename": filename,
                                    "file_path": str(file_path),
                                    "file_size": len(pdf_bytes),
                                    "mime_type": "application/pdf",
                                    "text": pdf_text,
                                })

                    close_btn = page.locator("#modalOders .btn-close")
                    if close_btn.is_visible():
                        close_btn.click()
                    else:
                        page.evaluate("document.querySelector('#modalOders .btn-close')?.click()")
                    page.wait_for_selector("#modalOders", state="hidden", timeout=10000)
                    page.wait_for_timeout(1000)
                except Exception as e:
                    logger.warning(f"Error reading PDF {idx + 1}: {e}")
        else:
            if not result["error"]:
                result["error"] = "Failed to solve CAPTCHA after maximum retries."

        browser.close()
        return result

