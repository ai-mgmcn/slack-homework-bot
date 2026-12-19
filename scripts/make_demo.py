"""Generate sample v1/v2 Word and PPT files and the comparison PDFs, without touching Slack.

    uv run python scripts/make_demo.py [output_dir]

Everything here is synthetic example text.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from factory import make_docx, make_pptx, png_bytes  # noqa: E402  (scripts/ is on sys.path)

from hwbot.config import load_config  # noqa: E402
from hwbot.bootstrap import build_service  # noqa: E402

WORD_V1 = [
    ("h1", "The State of Urban Public Transport"),
    ("p", "As cities grow, public transport plays an ever larger role in everyday travel."),
    ("p", "This essay first describes the metro and bus networks and then discusses their problems."),
    ("h1", "Problems"),
    ("p", "The main problems are limited route coverage, awkward transfers and crowding at peak hours."),
    ("li", "Limited route coverage"),
    ("li", "Awkward transfers"),
    ("p", "The system carries about 3 million passengers every day on weekdays."),
    ("h1", "Conclusion"),
    ("p", "Overall, public transport still has a lot of room to improve."),
]
WORD_V2 = [
    ("h1", "The State and Future of Urban Public Transport"),
    ("p", "As cities grow, public transport plays an ever larger role in everyday travel."),
    ("p", "This essay first describes the metro and bus networks, then systematically discusses their problems and proposes improvements."),
    ("h1", "Problems"),
    ("p", "The main problems are limited route coverage, awkward transfers, crowding at peak hours and few night services."),
    ("li", "Limited route coverage"),
    ("li", "Awkward transfers"),
    ("li", "Few night services"),
    ("p", "The system carries about 3.4 million passengers every day on weekdays."),
    ("h1", "Recommendations"),
    ("p", "Add night services and redesign the transfer routes at the main interchanges."),
    ("h1", "Conclusion"),
    ("p", "Overall, public transport still has a lot of room to improve, which needs government and operators to work together."),
]

PPT_V1 = [
    {"title": "Project overview", "body": ["Background: promoting waste sorting in the community", "Goal: improve sorting accuracy"], "notes": "Open with the background"},
    {"title": "Survey data", "body": ["Respondents: 200 households"], "table": [["Metric", "Value"], ["Participation", "60%"]]},
    {"title": "Plan", "body": ["Appoint sorting supervisors", "Put up more posters"], "image": png_bytes((30, 120, 200))},
    {"title": "Summary", "body": ["Thank you for listening"]},
]
PPT_V2 = [
    {"title": "Project overview", "body": ["Background: promoting waste sorting in the community", "Goal: raise sorting accuracy to 90%"], "notes": "Open with the background and why it matters"},
    {"title": "Plan", "body": ["Appoint sorting supervisors", "Put up more posters"], "image": png_bytes((200, 120, 30))},
    {"title": "Survey data", "body": ["Respondents: 200 households", "Period: March 2025"], "table": [["Metric", "Value"], ["Participation", "72%"]]},
    {"title": "Budget", "body": ["Posters and flyers: 2,000", "Supervisor allowance: 3,000"]},
    {"title": "Summary", "body": ["Thank you for listening"]},
]


def main() -> None:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "demo-output").resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as data:
        cfg = load_config({**os.environ, "HW_DATA_DIR": data}, require_tokens=False)
        service, blobs = build_service(cfg)
        files = {
            "essay": ("docx", (make_docx(out / "essay_v1.docx", WORD_V1), make_docx(out / "essay_v2.docx", WORD_V2))),
            "deck": ("pptx", (make_pptx(out / "deck_v1.pptx", PPT_V1), make_pptx(out / "deck_v2.pptx", PPT_V2))),
        }
        for name, (_, (v1, v2)) in files.items():
            for path in (v1, v2):
                service.submit("C1", "U1", name, blobs.stage_file(path), path.name)
            service.add_comment("C1", name, "UT", "Please add the source of the data in the first part")
            service.add_comment("C1", name, "UT", "The conclusion is too short, please expand it")
            service.resolve("C1", name, 2, "UT", "Added")
            result = service.compare("C1", name)
            target = out / result.filename
            target.write_bytes(result.pdf)
            print(f"{target}  —  {result.summary}")


if __name__ == "__main__":
    main()
