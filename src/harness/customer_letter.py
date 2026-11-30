"""Customer clarification letter: drafted by Claude, checked in code, approved by a human.

After the compliance analysis, the tendering team usually writes to the customer to clarify deviations
before pricing. This module drafts that letter in the customer's language, with three safeguards:

1. Data minimisation by construction: the model never sees the internal analysis. It receives only
   customer-safe facts built in code from the compliance matrix (requirement, our technical position,
   the question). Costs, margins, internal part numbers, ECOs, BOM ids, lessons learned and R&D content
   stay inside; the UI lists what was withheld.
2. Outbound guard: the draft (and any human edit) is scanned for prices, internal references, R&D markers
   and internal wording. Any finding blocks approval.
3. Human approval: only `engineering_lead` (or `admin`) can approve. Approval is logged with a SHA-256
   of the exact text, and only then is an .eml produced (X-Unsent: 1, so Outlook opens it as a draft:
   nothing is sent automatically).

Offline, a deterministic template writes the same letter from the same facts.
"""

from __future__ import annotations

import hashlib
import json
import re
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
from typing import Any

from src.harness.guardrails import (
    EXTERNAL_LLM_ROLE,
    RESTRICTED_IP_PATTERNS,
    append_audit_event,
    scan_for_ip_leakage,
)
from src.harness.llm_client import EnterpriseLLMClient, LLMUnavailable

APPROVER_ROLES = {"engineering_lead", "admin"}
SENDER_ADDRESS = "Tendering team <tendering@transfo-demo.example>"

_MONEY = re.compile(r"(?:€|\bEUR\b|\bUSD\b|\$)\s?\d[\d\s.,]*\d|\d[\d.,]*(?:\s?\d{3})*\s?(?:k€|€|\bEUR\b|\bUSD\b)", re.IGNORECASE)
_INTERNAL_REF = re.compile(r"\b(?:BOM|ECO|MEM|PT-DOC|BSH|ACOUST|CORE|RAD|TANK|OLTC|DETC|RD-IP|SUP|TND|SPEC|LTC)-[A-Z0-9][A-Z0-9-]*")
_INTERNAL_WORDS = re.compile(
    r"\b(margin|marge|cost price|prix de revient|unit cost|co[uû]t unitaire|lessons? learned|"
    r"retours? d'exp[ée]rience|second brain|internal only|usage interne)\b", re.IGNORECASE)

TEXT = {
    "en": {
        "subject": "Your enquiry {ref} – technical clarifications",
        "greeting": "Dear Sir or Madam,",
        "intro": "Thank you for your enquiry {ref}. Before we finalise our technical offer, we would like to raise the following points:",
        "outro": "Your answers will allow us to submit a compliant offer on time.",
        "closing": "Yours faithfully,",
        "signature": "Tendering team",
        "noise_ok": ("Acoustic performance: our standard design for this rating has a sound power level of {std:g} dB(A). "
                     "With our low-noise acoustic cladding (about -{att:g} dB(A)) we expect {ach:g} dB(A), which meets your limit of {target:g} dB(A)."),
        "noise_ok_q": "Please confirm that the limit is a sound power level measured according to IEC 60076-10, and that an acoustic cladding solution is acceptable.",
        "noise_ko": ("Acoustic performance: our standard design for this rating has a sound power level of {std:g} dB(A). "
                     "With our low-noise acoustic cladding (about -{att:g} dB(A)) we expect {ach:g} dB(A), above your limit of {target:g} dB(A)."),
        "noise_ko_q": "Could you confirm whether {ach:g} dB(A) would be acceptable, or whether the limit refers to a sound pressure level at a given distance?",
        "rip_req": "HV bushings: we will supply oil-free RIP composite bushings (IEC 60137), in line with your requirement.",
        "rip_alt": "HV bushings: our offer is based on oil-free RIP composite bushings (IEC 60137), our current product generation, instead of porcelain oil-impregnated bushings.",
        "rip_alt_q": "Please confirm that this is acceptable.",
        "generic": "{req}: your requirement ({target}) differs from our standard design.",
        "generic_q": "Please confirm whether an alternative can be considered.",
        "rating_partial": ("Rating: {request} is close to, but not identical with, a design in our current range. "
                           "We will adapt that design, which may affect the delivery period."),
        "rating_partial_q": "Please confirm the voltage ratio, rated power and applicable standard, and whether any tolerance on the rated power is acceptable.",
        "rating_new": ("Rating: {request} is outside our current standard range and needs a specific design study "
                       "before we can commit to performance and delivery."),
        "rating_new_q": "Please confirm the voltage ratio, rated power and applicable standard so that we can start the design study.",
        "other": "Other points to confirm:",
    },
    "fr": {
        "subject": "Votre consultation {ref} – demande de précisions techniques",
        "greeting": "Madame, Monsieur,",
        "intro": "Nous vous remercions pour votre consultation {ref}. Avant de finaliser notre offre technique, nous souhaitons vous soumettre les points suivants :",
        "outro": "Votre retour sur ces points nous permettra de vous remettre une offre conforme dans les délais.",
        "closing": "Nous vous prions d'agréer, Madame, Monsieur, nos salutations distinguées.",
        "signature": "L'équipe Appels d'offres",
        "noise_ok": ("Performance acoustique : notre conception standard pour cette puissance présente un niveau de puissance acoustique de {std:g} dB(A). "
                     "Avec notre habillage acoustique basse émission (environ -{att:g} dB(A)), nous visons {ach:g} dB(A), ce qui respecte votre limite de {target:g} dB(A)."),
        "noise_ok_q": "Pouvez-vous confirmer qu'il s'agit d'un niveau de puissance acoustique mesuré selon la CEI 60076-10, et qu'une solution d'habillage acoustique est acceptable ?",
        "noise_ko": ("Performance acoustique : notre conception standard pour cette puissance présente un niveau de puissance acoustique de {std:g} dB(A). "
                     "Avec notre habillage acoustique basse émission (environ -{att:g} dB(A)), nous atteignons environ {ach:g} dB(A), au-dessus de votre limite de {target:g} dB(A)."),
        "noise_ko_q": "Pouvez-vous nous indiquer si {ach:g} dB(A) serait acceptable, ou si la limite porte sur un niveau de pression acoustique à une distance donnée ?",
        "rip_req": "Traversées HT : nous fournirons des traversées composites sèches de type RIP (CEI 60137), conformément à votre demande.",
        "rip_alt": "Traversées HT : notre offre est basée sur des traversées composites sèches de type RIP (CEI 60137), notre génération actuelle, au lieu de traversées porcelaine à huile.",
        "rip_alt_q": "Pouvez-vous confirmer que cela vous convient ?",
        "generic": "{req} : votre exigence ({target}) diffère de notre conception standard.",
        "generic_q": "Pouvez-vous nous indiquer si une alternative peut être envisagée ?",
        "rating_partial": ("Caractéristiques assignées : {request} est proche d'une conception de notre gamme actuelle, sans lui être identique. "
                           "Nous adapterons cette conception, ce qui peut avoir un impact sur le délai."),
        "rating_partial_q": "Pouvez-vous confirmer le rapport de tension, la puissance assignée et la norme applicable, et nous indiquer si une tolérance sur la puissance est acceptable ?",
        "rating_new": ("Caractéristiques assignées : {request} sort de notre gamme standard actuelle et nécessite une étude de conception spécifique "
                       "avant tout engagement sur les performances et le délai."),
        "rating_new_q": "Pouvez-vous confirmer le rapport de tension, la puissance assignée et la norme applicable afin que nous puissions lancer l'étude ?",
        "other": "Autres points à confirmer :",
    },
}

SYSTEM_PROMPT = (
    "You write a short, formal clarification letter from the tendering team of a power-transformer "
    "manufacturer to a customer, in {language}. Use ONLY the facts in the JSON given by the user. "
    "Never mention prices, costs, margins, internal part numbers, internal document or lesson references, "
    "or anything that is not in the facts. Do not promise delivery dates or commercial terms. Keep every "
    "number exactly as given. Merge related points and ask each question once. "
    "Output format: first line \"{subject_word} ...\", one blank line, then the letter (greeting, numbered "
    "points, closing), at most 230 words, signed \"{signature}\". No placeholders and no personal names."
)


# ---------------------------------------------------------------------------------------------
# Customer-safe facts (built in code: the model never sees the internal analysis)
# ---------------------------------------------------------------------------------------------
def customer_points(res: dict[str, Any], lang: str) -> list[dict[str, str | None]]:
    t = TEXT[lang]
    req, bom = res["extracted_requirements"], res["plm_check"].get("bom", {})
    points: list[dict[str, str | None]] = []
    for row in res["compliance_matrix"]:
        if row["status"] == "COMPLIANT":
            continue
        if row["requirement"].startswith("Acoustic"):
            att_match = re.search(r"\(-(\d+(?:\.\d+)?) dB", row["notes"])
            att = float(att_match.group(1)) if att_match else 4.0
            std, target = float(bom["max_noise_db"]), float(req["max_noise_db"])
            ach = std - att
            key = "noise_ok" if ach <= target else "noise_ko"
            fmt = {"std": std, "att": att, "ach": ach, "target": target}
            points.append({"topic": "acoustic", "position": t[key].format(**fmt), "question": t[key + "_q"].format(**fmt)})
        elif row["requirement"].startswith("Voltage & Power"):
            key = "rating_partial" if row["status"] == "DEVIATION_MITIGATION_REQUIRED" else "rating_new"
            points.append({"topic": "rating", "position": t[key].format(request=_request(req)), "question": t[key + "_q"]})
        elif "Bushing" in row["requirement"]:
            if req["requires_oil_free_rip_bushing"]:
                points.append({"topic": "bushings", "position": t["rip_req"], "question": None})
            else:
                points.append({"topic": "bushings", "position": t["rip_alt"], "question": t["rip_alt_q"]})
        else:
            points.append({"topic": "other", "position": t["generic"].format(req=row["requirement"], target=row["customer_target"]),
                           "question": t["generic_q"]})
    return points


def _request(req: dict[str, Any]) -> str:
    return f"{req['voltage_kv']}, {req['power_mva']:g} MVA, {req['standard']}"


def build_facts(res: dict[str, Any], lang: str, open_questions: list[str] | None = None) -> dict[str, Any]:
    req = res["extracted_requirements"]
    return {
        "language": lang,
        "customer": req["customer"],
        "customer_reference": req["rfq_ref"],
        "request": _request(req),
        "points": customer_points(res, lang),
        "other_questions_from_the_request": list(open_questions or []),
    }


def withheld_items(res: dict[str, Any]) -> list[str]:
    """Internal facts present in the analysis and deliberately kept out of the model prompt and letter."""
    plm = res.get("plm_check", {})
    internal = json.dumps({
        "matrix": [r["notes"] + " " + r["plm_baseline"] for r in res.get("compliance_matrix", [])],
        "alerts": plm.get("obsolete_alerts", []),
        "bom": plm.get("bom", {}).get("bom_id"),
        "memories": [m.get("memory_id") for m in res.get("second_brain", {}).get("active_memories", [])],
    }, ensure_ascii=False)
    refs = sorted(set(_INTERNAL_REF.findall(internal)))
    money = sorted(set(m.strip() for m in _MONEY.findall(internal)))
    items = refs + money
    if plm.get("estimated_material_cost_eur"):
        items.append(f"material cost €{plm['estimated_material_cost_eur']:,.0f}")
    post = plm.get("post_eco_material_cost_eur")
    if post and post != plm.get("estimated_material_cost_eur"):
        items.append(f"material cost after ECO €{post:,.0f}")
    return items


# ---------------------------------------------------------------------------------------------
# Outbound guard
# ---------------------------------------------------------------------------------------------
def scan_customer_outbound(text: str) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    for label, pattern in (("price or cost", _MONEY), ("internal reference", _INTERNAL_REF),
                           ("internal wording", _INTERNAL_WORDS)):
        for m in pattern.finditer(text or ""):
            findings.append({"label": label, "match": m.group(0).strip()})
    for pattern in RESTRICTED_IP_PATTERNS:
        for m in re.finditer(pattern, text or ""):
            findings.append({"label": "R&D trade secret", "match": m.group(0)})
    seen, unique = set(), []
    for f in findings:
        if (f["label"], f["match"]) not in seen:
            seen.add((f["label"], f["match"]))
            unique.append(f)
    return unique


def unsupported_numbers(text: str, facts: dict[str, Any]) -> list[str]:
    """Numbers in the draft that do not appear in the facts (dates, delays or values the model added)."""
    allowed = set(re.findall(r"\d+(?:[.,]\d+)?", json.dumps(facts, ensure_ascii=False)))
    allowed |= {a.replace(".", ",") for a in allowed} | {a.replace(",", ".") for a in allowed}
    found = re.findall(r"(?<![\w-])\d+(?:[.,]\d+)?", text or "")
    return sorted({n for n in found if n not in allowed and not re.fullmatch(r"[1-9]", n)})


# ---------------------------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------------------------
def template_letter(facts: dict[str, Any]) -> tuple[str, str]:
    t = TEXT[facts["language"]]
    ref = facts["customer_reference"]
    lines = [t["greeting"], "", t["intro"].format(ref=ref), ""]
    for i, p in enumerate(facts["points"], 1):
        lines.append(f"{i}. {p['position']}" + (f" {p['question']}" if p["question"] else ""))
    if facts["other_questions_from_the_request"]:
        lines += ["", t["other"]] + [f"- {q}" for q in facts["other_questions_from_the_request"]]
    lines += ["", t["outro"], "", t["closing"], t["signature"]]
    return t["subject"].format(ref=ref), "\n".join(lines)


def _split_subject(text: str, fallback: str) -> tuple[str, str]:
    lines = text.strip().splitlines()
    if lines and re.match(r"^\s*(subject|objet)\s*:", lines[0], re.IGNORECASE):
        return lines[0].split(":", 1)[1].strip() or fallback, "\n".join(lines[1:]).strip()
    return fallback, text.strip()


def draft_letter(res: dict[str, Any], lang: str, llm: EnterpriseLLMClient, open_questions: list[str] | None = None,
                 reply_subject: str | None = None) -> dict[str, Any]:
    facts = build_facts(res, lang, open_questions)
    subject, body = template_letter(facts)
    out: dict[str, Any] = {"facts": facts, "withheld": withheld_items(res), "tokens": 0, "reason": None,
                           "mode": "deterministic_template", "prompt_sent": None, "warnings": []}
    if not facts["points"] and not facts["other_questions_from_the_request"]:
        out.update(subject=subject, body=body, mode="nothing_to_clarify")
        return out
    facts_json = json.dumps(facts, ensure_ascii=False, indent=1)
    if scan_for_ip_leakage(facts_json, EXTERNAL_LLM_ROLE) or scan_customer_outbound(facts_json):
        out.update(reason="facts failed the outbound check (not sent)")
    else:
        t = TEXT[lang]
        system = SYSTEM_PROMPT.format(language="French" if lang == "fr" else "English",
                                      subject_word="Objet :" if lang == "fr" else "Subject:", signature=t["signature"])
        prompt = f"Facts (customer-safe JSON):\n<facts>\n{facts_json}\n</facts>"
        try:
            text, in_tok, out_tok = llm.generate(system, prompt, max_tokens=900)
            subject, body = _split_subject(text, subject)
            out.update(mode=llm.mode_label, tokens=in_tok + out_tok, prompt_sent=prompt)
            extra = unsupported_numbers(body, facts)
            if extra:
                out["warnings"].append("Numbers not in the facts: " + ", ".join(extra) + ". Check before approving.")
        except LLMUnavailable as exc:
            out.update(reason=exc.reason)
    if reply_subject:
        subject = reply_subject if reply_subject.lower().startswith("re:") else f"RE: {reply_subject}"
    out.update(subject=subject, body=body)
    out["findings"] = scan_customer_outbound(subject + "\n" + body)
    append_audit_event({"event": "customer_letter_drafted", "user_role": res.get("user_role"),
                        "rfq_ref": res["extracted_requirements"]["rfq_ref"],
                        "language": lang, "mode": out["mode"], "reason": out["reason"], "points": len(facts["points"]),
                        "withheld_count": len(out["withheld"]), "findings": len(out["findings"])})
    return out


# ---------------------------------------------------------------------------------------------
# Approval and export
# ---------------------------------------------------------------------------------------------
def approve_letter(subject: str, body: str, rfq_ref: str, approver_role: str, to_address: str | None = None) -> dict[str, Any]:
    if approver_role not in APPROVER_ROLES:
        raise PermissionError(f"Only {sorted(APPROVER_ROLES)} can approve a customer letter.")
    findings = scan_customer_outbound(subject + "\n" + body)
    if findings:
        raise ValueError("Outbound check failed: " + ", ".join(f["match"] for f in findings))
    digest = hashlib.sha256((subject + "\n\n" + body).encode("utf-8")).hexdigest()
    append_audit_event({"event": "customer_letter_approved", "rfq_ref": rfq_ref, "approver_role": approver_role,
                        "sha256": digest, "to": to_address or ""})
    return {"sha256": digest, "approver_role": approver_role, "eml": build_eml(subject, body, to_address)}


def build_eml(subject: str, body: str, to_address: str | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = SENDER_ADDRESS
    if to_address:
        msg["To"] = to_address
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["X-Unsent"] = "1"  # Outlook opens it as an editable draft: a person still presses Send
    msg.set_content(body, charset="utf-8")
    return msg.as_bytes(policy=SMTP)
