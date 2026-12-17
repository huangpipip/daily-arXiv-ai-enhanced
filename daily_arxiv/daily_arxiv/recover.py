"""Reconcile RSS with complete official arXiv category listings."""
import argparse
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from lxml import html

if __package__:
    from .enrich import DEFAULT_USER_AGENT, write_jsonl_atomic
else:
    from enrich import DEFAULT_USER_AGENT, write_jsonl_atomic

ATOM = {"a": "http://www.w3.org/2005/Atom"}
CHECKPOINT = "announcement-dates.json"


class Archive:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = DEFAULT_USER_AGENT
        self.last_request = 0

    def get(self, url, **params):
        for attempt in range(4):
            time.sleep(max(0, 3 - (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            try:
                response = self.session.get(url, params=params, timeout=45)
                response.raise_for_status()
                return response.content
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(5 * 2**attempt)

    def listing(self, category, period):
        groups = defaultdict(set)
        counts = defaultdict(int)
        expected = {}
        seen = set()
        skip = 0
        expected_total = None
        while True:
            doc = html.fromstring(self.get(f"https://arxiv.org/list/{category}/{period}",
                                           skip=skip, show=2000))
            total = int(re.search(r"Total of ([\d,]+) entr", doc.xpath(
                "string(//div[@class='paging'])")).group(1).replace(",", ""))
            if expected_total is not None and total != expected_total:
                raise ValueError(f"Listing changed during pagination: {category}/{period}")
            expected_total = total
            before = len(seen)
            for block in doc.xpath("//dl[@id='articles']"):
                day = None
                if period == "recent":
                    label = block.xpath("string(h3)").strip()
                    day = datetime.strptime(label.split(" (")[0], "%a, %d %b %Y").date()
                    count = re.search(r"of (\d+) entr", label)
                    if count:
                        expected[day] = int(count[1])
                    elif block.xpath("p[normalize-space(.)='No updates for this time period.']") and not block.xpath("dt"):
                        expected[day] = 0
                    else:
                        raise ValueError(f"Missing announcement count for {category}: {label!r}")
                for dt in block.xpath("dt"):
                    href, = dt.xpath("a[@title='Abstract']/@href")
                    paper_id = href.split("/")[-1]
                    if paper_id in seen:
                        raise ValueError(f"Duplicate listing entry: {paper_id}")
                    seen.add(paper_id)
                    counts[day] += 1
                    subject = dt.xpath("string(following-sibling::*[1][self::dd]//span[@class='primary-subject'])")
                    primary = re.search(r"\(([^()]+)\)\s*$", subject)[1]
                    if primary == category:
                        groups[day].add(paper_id)
            skip = len(seen)
            if skip == total:
                break
            if skip > total or skip == before:
                raise ValueError(f"Incomplete {category}/{period} listing")
        for day, count in expected.items():
            if counts[day] != count:
                raise ValueError(f"Incomplete {category} issue on {day}")
            groups.setdefault(day, set())  # Include confirmed quiet days.
        return groups

    def records(self, ids):
        ids = sorted(ids)
        result = []
        for start in range(0, len(ids), 50):
            batch = ids[start:start + 50]
            root = ET.fromstring(self.get("https://export.arxiv.org/api/query",
                                          id_list=",".join(batch), max_results=len(batch)))
            found = set()
            for entry in root.findall("a:entry", ATOM):
                def field(name):
                    return " ".join(entry.findtext("a:" + name, "", ATOM).split())
                paper_id = re.sub(r"v\d+$", "", field("id").split("/")[-1])
                authors = [n.text for n in entry.findall("a:author/a:name", ATOM)]
                categories = [c.attrib["term"] for c in entry.findall("a:category", ATOM)]
                title, summary = field("title"), field("summary")
                if not all((authors, categories, title, summary)) or paper_id in found:
                    raise ValueError(f"Incomplete metadata for {paper_id}")
                found.add(paper_id)
                result.append(dict(id=paper_id, pdf=f"https://arxiv.org/pdf/{paper_id}",
                                   abs=f"https://arxiv.org/abs/{paper_id}", authors=authors,
                                   title=title, categories=categories, comment=None, summary=summary))
            if found != set(batch):
                raise ValueError(f"Missing or unexpected arXiv records: {found ^ set(batch)}")
        return result


def reconcile(archive, categories, positions, known, rss):
    recovered = set()
    updated = dict(positions)
    for category in categories:
        recent = archive.listing(category, "recent")
        # A validated zero-total recent list may have no date headings. Verify
        # monthly archives before advancing even a quiet category in this case.
        undated = not recent
        if undated:
            recent = {datetime.now(timezone.utc).date() - timedelta(days=1): set()}
        previous = date.fromisoformat(positions[category]) if category in positions else min(recent)
        if max(recent) < previous:
            raise ValueError(f"Stale announcement list for {category}")
        if undated or previous < min(recent):
            # Monthly archives group by identifier month. Include the preceding
            # month for announcements at the month boundary and deduplicate globally.
            month = (previous.replace(day=1) - timedelta(days=1)).replace(day=1)
            while month <= max(recent):
                recovered.update(archive.listing(category, month.strftime("%Y-%m")).get(None, ()))
                month = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
        for day, ids in recent.items():
            if day >= previous:
                recovered.update(ids)
        updated[category] = max(recent).isoformat()
    by_id = {paper["id"]: paper for paper in rss}
    for paper in archive.records(recovered - known - by_id.keys()):
        by_id[paper["id"]] = paper
    return list(by_id.values()), updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    history = args.history_dir
    checkpoint = history / CHECKPOINT
    positions = json.loads(checkpoint.read_text()) if checkpoint.exists() else {}
    categories = list(dict.fromkeys(c.strip() for c in os.environ["CATEGORIES"].split(",") if c.strip()))
    known = set()
    for path in history.glob("????-??-??.jsonl"):
        with path.open() as stream:
            known.update(json.loads(line)["id"] for line in stream if line.strip())
    rss = [json.loads(line) for line in args.output.read_text().splitlines()]
    records, updated = reconcile(Archive(), categories, positions, known, rss)
    write_jsonl_atomic(records, args.output)
    (args.output.parent / CHECKPOINT).write_text(json.dumps(updated, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
