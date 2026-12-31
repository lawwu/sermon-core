"""Time a site build's work in sermon-core on a synthetic archive.

    uv run python benchmarks/archive.py [--sermons 400] [--digest]

Loads the archive, groups it into series, and finds the Bible references in
every paragraph: what a site does on each build. The text is random words with
references mixed in, from a fixed seed, so every run gets the same archive.
--digest also prints a hash of all the results, to compare two versions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import sermon_core as sc

WORDS = (  # noqa: SIM905 - 100 separate literals are harder to read
    "the and of to that in a is we he you it God for his was not this with be Jesus Lord as are "
    "have but they who what so our him all from will your my one when Christ love grace faith by "
    "people say because know do there us if their life those can them has heart Spirit had then "
    "world sin just would were word about how these come John Mark James father church first "
    "second third given goes numbers judge job acts remember song reading marriage gentle "
    "example promise romance looked judgment generation isolated journey philosophy"
).split()
REFERENCES = ["Romans 8:28", "Romans 828", "1 John 4", "First Corinthians 13:4-7", "Psalm 23",
              "Jude 24", "Genesis 1.1", "Romans 124", "Song of Solomon 2:1", "Isaiah 53:5"]
RULES = [
    {"slug": "luke", "title": "Luke", "category": "book", "book": "Luke", "pattern": "Sunday"},
    {"slug": "romans", "title": "Romans", "category": "book", "book": "Romans"},
    {"slug": "advent", "title": "Advent", "category": "season", "pattern": r"advent|christmas"},
]


def write_archive(root: Path, sermons: int, minutes: int = 45) -> SimpleNamespace:
    rng = random.Random(0)
    transcripts = root / "transcripts"
    transcripts.mkdir()
    metadata = {}
    for n in range(sermons):
        video_id = f"video{n:06d}"
        title = rng.choice(["Sunday Message", "Advent Hope", "Bible Study: " + rng.choice(REFERENCES)])
        metadata[video_id] = {"title": title, "duration": minutes * 60,
                              "upload_date": f"{2015 + n % 10}{1 + n % 12:02d}{1 + n % 28:02d}"}
        lines = []
        for start in range(0, minutes * 60, 6):  # a sentence every 6 s, about 150 words a minute
            words: list[str] = [*rng.choices(WORDS, k=15)]
            if rng.random() < 0.05:
                words.insert(rng.randrange(15), rng.choice(REFERENCES))
            stamp = [f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}.000" for s in (start, start + 6)]
            lines.append(f"[{stamp[0]} --> {stamp[1]}]   {' '.join(words)}.")
        (transcripts / f"{video_id}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    return SimpleNamespace(name="benchmark", youtube_channel="", metadata_path=root / "metadata.json",
                           transcripts_dir=transcripts, whisper_bin=None, whisper_model=None)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sermons", type=int, default=400)
    parser.add_argument("--digest", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        source = write_archive(Path(tmp), args.sermons)
        t0 = time.perf_counter()
        corpus = sc.load(source)
        t1 = time.perf_counter()
        groups = sc.group_series(corpus.sermons, RULES)
        t2 = time.perf_counter()
        found = [list(sc.find_references(p.text)) for s in corpus.sermons for p in s.paragraphs]
        t3 = time.perf_counter()
    print(f"load {t1 - t0:.3f}s  group_series {t2 - t1:.3f}s  find_references {t3 - t2:.3f}s  "
          f"total {t3 - t0:.3f}s  ({args.sermons} sermons, {sum(map(len, found))} references)")
    if args.digest:
        print(hashlib.sha256(repr((corpus, groups, found)).encode()).hexdigest())


if __name__ == "__main__":
    main()
