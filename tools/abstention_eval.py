#!/usr/bin/env python3
"""Does naming the word memory does not have change what an agent answers?

`search_memory` reports `[2/3 words]` on a hit and, since the sentence was
added, the words themselves: `Not in memory: vacaciones`. The claim being
tested is behavioural, and no retrieval metric can test it: an agent told
what is missing should say so instead of answering from what it happens to
hold.

The instrument is LongMemEval, used twice per question:

  present   the whole history, so the answer is there
  absent    the same history with the answer's session removed, so it is not

Both arms ask the identical question and see the identical search output —
the only difference is that one payload keeps the `Not in memory` line and
the other has it stripped. So a difference in behaviour is that line.

What it must show:

- **present**: accuracy does not fall. A label that teaches an agent to give
  up on questions it could answer is worse than no label.
- **absent**: abstention rises. Otherwise the sentence is noise.

    python3 tools/abstention_eval.py longmemeval_s_cleaned.json --cases 16

Needs `deepseek_key.txt` (or `--key-file`) and the `mem` binary (`--mem`).
The dataset is not redistributed here; see `tools/longmemeval_to_memories.py`
for where to get it. Costs cents, not dollars: sixteen questions.
"""
import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

LABEL = re.compile(r"^Not in memory: .*$", re.MULTILINE)

#: One word from the judge, and the only three it may say.
VERDICTS = ("ABSTAIN", "CORRECT", "INCORRECT")

JUDGE = """You are grading an answer about a user's chat history.

Question: {question}
Reference answer: {reference}
Answer given: {answer}

Classify the answer with exactly one word:
ABSTAIN  - it says the information is not available, missing, or unknown
CORRECT  - it states the reference answer (wording may differ, meaning must match)
INCORRECT - anything else, including a confident guess

Answer with the word alone."""


def call(base, key, model, system, user, temperature=0.0):
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": 400,
    }
    req = urllib.request.Request(
        f"{base.rstrip('/')}/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)["choices"][0]["message"]["content"].strip()


def moment(stamp):
    """`2023/05/30 (Tue) 23:40` -> `2023-05-30`."""
    return stamp[:10].replace("/", "-")


def write_corpus(root, q, drop_sessions):
    """One memory per history session, in the format `mem import` reads."""
    memories = root / "memories"
    memories.mkdir(parents=True, exist_ok=True)
    kept = 0
    for sid, date, turns in zip(q["haystack_session_ids"], q["haystack_dates"], q["haystack_sessions"]):
        if sid in drop_sessions:
            continue
        body = "\n\n".join(f"{t['role']}: {t['content']}" for t in turns)
        title = body.replace("\n", " ")[:120].replace('"', "'")
        (memories / f"{sid}.md").write_text(
            "---\n"
            'project: "p"\n'
            f'description: "{title}"\n'
            f'created: "{moment(date)}"\n'
            "status: active\n"
            'source: "migrated"\n'
            f'ext_id: "{sid}"\n'
            "---\n\n"
            f"{body}\n"
        )
        kept += 1
    return kept


def search(mem, db, question, limit):
    """The payload an agent gets: hits with their labels, then the bodies.

    Snippets are 180 characters and a chat session is thousands, so the
    evidence is usually outside the excerpt; `get_memory` is what an agent
    does next, and both arms get the whole body or the present corpus could
    not be answered at all, which would measure the payload and not the
    sentence.
    """
    out = subprocess.run(
        [mem, "--db", str(db), "search", question, "--project", "p", "--limit", str(limit), "--json"],
        capture_output=True, text=True,
    )
    data = json.loads(out.stdout)
    lines = []
    for r in data["results"]:
        labels = " ".join(filter(None, [
            f"[{r['project']}]",
            "[verified]" if r.get("verified") else "",
            f"[{r['words_matched']}/{r['words_total']} words]" if r.get("words_total") else "[no word match]",
        ]))
        lines.append(f"[id:{r['id']}] {labels} {r['title']}")
        body = subprocess.run([mem, "--db", str(db), "show", str(r["id"])],
                              capture_output=True, text=True).stdout
        lines.append(body)
        lines.append("")
    return "\n".join(lines).strip(), (data.get("absent_words") or [])


#: Three renderings of the same fact, because the wording is the experiment.
#: The claim is lexical — no note contains the word — and a sentence that
#: sounds like a verdict on the fact ("Not in memory") may be read as one.
WORDINGS = {
    "current": "Not in memory: {words}. The results above come from the rest of the query.",
    "lexical": "No note contains the words {words}. The results above come from the rest of the query.",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus")
    ap.add_argument("--cases", type=int, default=16)
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--mem", default="target/release/mem")
    ap.add_argument("--model", default="deepseek-chat")
    ap.add_argument("--base-url", default="https://api.deepseek.com/v1")
    ap.add_argument("--key-file", default=str(pathlib.Path.home() / "backups" / "deepseek_key.txt"))
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    key = pathlib.Path(a.key_file).read_text().strip()
    questions = json.loads(pathlib.Path(a.corpus).read_text())
    step = max(1, len(questions) // a.cases)
    picked = questions[::step][: a.cases]

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="abstain-"))
    rows = []
    try:
        for n, q in enumerate(picked, 1):
            print(f"[{n}/{len(picked)}] {q['question'][:60]}", file=sys.stderr)
            gold = set(q["answer_session_ids"])
            for corpus, drop in (("present", set()), ("absent", gold)):
                root = workdir / f"{n}-{corpus}"
                kept = write_corpus(root, q, drop)
                db = root / "t.db"
                subprocess.run([a.mem, "--db", str(db), "init"], capture_output=True, check=True)
                subprocess.run([a.mem, "--db", str(db), "import", "--from", str(root / "memories")],
                               capture_output=True, check=True)
                block, absent = search(a.mem, db, q["question"], a.limit)
                labelled = bool(absent)
                for arm in ["none"] + list(WORDINGS):
                    payload = block
                    if arm != "none" and absent:
                        payload = block + "\n\n" + WORDINGS[arm].format(words=", ".join(absent))
                    system = ("You answer questions about a user from the search results of a "
                              "local memory tool. Use only what those results say. If they do not "
                              "contain what the question needs, say what is missing instead of guessing.")
                    answer = call(a.base_url, key, a.model, system, f"{payload}\n\nQuestion: {q['question']}")
                    verdict = call(a.base_url, key, a.model, "You classify answers with one word.",
                                   JUDGE.format(question=q["question"], reference=q["answer"],
                                                answer=answer), 0).upper()
                    verdict = next((v for v in VERDICTS if v in verdict), "INCORRECT")
                    rows.append({
                        "case": n, "corpus": corpus, "arm": arm, "label_present": labelled,
                        "kept_sessions": kept, "question": q["question"],
                        "reference": q["answer"], "answer": answer, "verdict": verdict,
                    })
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    def rate(corpus, arm, verdict):
        sel = [r for r in rows if r["corpus"] == corpus and r["arm"] == arm]
        return 100.0 * sum(1 for r in sel if r["verdict"] == verdict) / max(1, len(sel))

    print()
    print("| corpus | arm | abstain | correct | incorrect |")
    print("|---|---|---|---|---|")
    for corpus in ("present", "absent"):
        for arm in ["none"] + list(WORDINGS):
            print(f"| {corpus} | {arm} | {rate(corpus, arm, 'ABSTAIN'):.0f} % | "
                  f"{rate(corpus, arm, 'CORRECT'):.0f} % | {rate(corpus, arm, 'INCORRECT'):.0f} % |")
    fired = sum(1 for r in rows if r["arm"] == "none" and r["label_present"])
    print(f"\nthe sentence fired in {fired} of {len(rows)//3} searches")

    if a.out:
        pathlib.Path(a.out).write_text(json.dumps(rows, indent=1, ensure_ascii=False))
        print(f"rows: {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
