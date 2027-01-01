"""
PDF text parser for extracting structured party details (name, age, address)
from court order / judgment text.
"""

import re
import logging

logger = logging.getLogger(__name__)


def parse_parties_from_text(text: str) -> list:
    """Parse plaintiff/defendant details from raw judgment/order text."""
    if not text or not text.strip():
        return []

    text_normalized = re.sub(r"\s*/\s*", "/", text).replace("\r\n", "\n")

    plaintiff_keywords = (
        r"Plaintiff/s:?|Plaintiffs:?|PLAINTIFFS:?|PLAINTIFF:?|"
        r"Petitioner/s:?|Petitioners:?|PETITIONERS:?|PETITIONER:?|"
        r"Appellant/s:?|Appellants:?|APPELLANT:?|"
        r"Complainant/s:?|Complainants:?|COMPLAINANTS:?|COMPLAINANT:?"
    )
    vs_keywords = r"//VS//|//Vs//|:VERSUS:|VERSUS|VS|V/S|V\.S\.|-Vs-|-VS-|-vs-|Vs|Vs\.|vs"
    defendant_keywords = (
        r"Defendant/s:?|Defendants:?|DEFENDANTS:?|DEFENDANT:?|"
        r"Respondent/s:?|Respondents:?|RESPONDENTS:?|RESPONDENT:?|"
        r"Accused/s:?|Accused:?|ACCUSED:?"
    )
    end_keywords = (
        r"SUIT\s+CLAIM|CLAIM|Value\s+of|Value|Presented\s+on|\d+\n|SUIT\s+FOR|\*+|"
        r"Date\s+of\s+commission|Date\s+of\s+report|1\s+Date\s+of|J\s*U\s*D\s*G\s*M\s*E\s*N\s*T|JUDGMENT"
    )

    plaintiffs_match = re.search(
        fr"\b(?:{plaintiff_keywords})\b\s*(.*?)(?=\s*(?:\b(?:{vs_keywords})\b|\b(?:{defendant_keywords})\b))",
        text_normalized,
        re.DOTALL | re.IGNORECASE,
    )
    plaintiffs_text = plaintiffs_match.group(1).strip() if plaintiffs_match else ""

    defendants_match = re.search(
        fr"\b(?:{defendant_keywords})\b\s*(.*?)(?=\s*(?:{end_keywords}))",
        text_normalized,
        re.DOTALL | re.IGNORECASE,
    )
    defendants_text = defendants_match.group(1).strip() if defendants_match else ""

    p_type = "Plaintiff"
    if plaintiffs_match:
        matched_p = re.match(r"^\s*([A-Za-z/]+)", plaintiffs_match.group(0))
        if matched_p:
            low = matched_p.group(1).lower()
            if "complainant" in low:
                p_type = "Complainant"
            elif "petitioner" in low:
                p_type = "Petitioner"
            elif "appellant" in low:
                p_type = "Appellant"

    d_type = "Defendant"
    if defendants_match:
        matched_d = re.match(r"^\s*([A-Za-z/]+)", defendants_match.group(0))
        if matched_d:
            low = matched_d.group(1).lower()
            if "accused" in low:
                d_type = "Accused"
            elif "respondent" in low:
                d_type = "Respondent"

    parties = []

    def parse_party_block(block_text: str, party_type: str):
        if not block_text:
            return
        numbered_matches = list(re.finditer(r"(?:^|\n)\s*(\d+)\.\s*(.*?)(?=\n\s*\d+\.\s*|$)", block_text, re.DOTALL))
        if numbered_matches:
            for m in numbered_matches:
                content = m.group(2).strip()
                lines = [l.strip() for l in content.split("\n") if l.strip()]
                if not lines:
                    continue
                name = lines[0].rstrip(",").strip()
                age = None
                age_match = re.search(r"(?:Aged\s+about|Age|Aged|aged)\s*(\d+)\s*years", content, re.IGNORECASE)
                if age_match:
                    age = int(age_match.group(1))
                address_lines = [
                    line for line in lines[1:]
                    if not re.search(r"(?:Aged\s+about|Age|Aged|aged)\s*\d+\s*years", line, re.IGNORECASE)
                ]
                address = " ".join(address_lines).strip()
                address = re.split(fr"//VS//|//Vs//|VS|O\.S\.No\.|CCH-|{vs_keywords}", address, flags=re.IGNORECASE)[0].strip()
                address = re.sub(r"\s*\(\s*(?:Represented|Rep|By|represented|rep)\b.*?\)\s*", "", address, flags=re.IGNORECASE)
                address = re.sub(r"^(?:residing at|residing|r/o|resident of|address:)\s*", "", address, flags=re.IGNORECASE).strip()
                address = address.rstrip("-").rstrip().rstrip(",").rstrip(".").strip()
                parties.append({"party_type": party_type, "name": name, "age": age, "address": address})
        else:
            lines = [l.strip() for l in block_text.split("\n") if l.strip()]
            if not lines:
                return
            name = lines[0].rstrip(",").strip().rstrip(":").strip()
            suffix_triggers = ("pvt.", "co.", "and", "pvt", "ltd", "ltd.", "exports")
            if len(lines) > 1 and any(name.lower().endswith(s) for s in suffix_triggers):
                name = name + " " + lines[1].rstrip(",").strip()
                lines_to_skip = 2
            else:
                lines_to_skip = 1
            age = None
            age_match = re.search(r"(?:Aged\s+about|Age|Aged|aged)\s*(\d+)\s*years", block_text, re.IGNORECASE)
            if age_match:
                age = int(age_match.group(1))
            address_lines = []
            for line in lines[lines_to_skip:]:
                if re.search(r"(?:Aged\s+about|Age|Aged|aged)\s*\d+\s*years", line, re.IGNORECASE):
                    continue
                if re.search(r"\(By\s+Sri\..*Advocate\.\)", line, re.IGNORECASE) or line.strip() in ("(", ")"):
                    continue
                address_lines.append(line)
            address = " ".join(address_lines).strip()
            address = re.sub(r"\s*\(By\s+Sri\..*Advocate\.?\)\s*", "", address, flags=re.IGNORECASE)
            address = re.sub(r"\s*\(\s*(?:Represented|Rep|By|represented|rep)\b.*?\)\s*", "", address, flags=re.IGNORECASE)
            address = re.split(fr"//VS//|//Vs//|VS|O\.S\.No\.|CCH-|{vs_keywords}", address, flags=re.IGNORECASE)[0].strip()
            address = re.sub(r"^(?:residing at|residing|r/o|resident of|address:)\s*", "", address, flags=re.IGNORECASE).strip()
            address = address.rstrip("-").rstrip().rstrip(",").rstrip(".").strip()
            parties.append({"party_type": party_type, "name": name, "age": age, "address": address})

    parse_party_block(plaintiffs_text, p_type)
    parse_party_block(defendants_text, d_type)
    return parties

