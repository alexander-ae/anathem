#!/usr/bin/env python3
"""Answers a benchmark's questions with and without anathem's memory, and scores them.

`mem eval` measures retrieval: whether the evidence reached the model. This
measures the other half — whether a model then answers correctly — which is
the only axis on which the memory products' published numbers can be put
beside anything.

**anathem itself never calls a model**, and nothing here is part of it: this
is a benchmark harness that spends someone's API budget, and it lives in
`tools/` for the same reason `longmemeval_to_memories.py` does.

Four arms, one model answering all of them, so the difference is the memory
and not the model:

  full   the whole conversation in the prompt, no retrieval
  cards  exactly what `search_memory` returns, verbatim — 20 candidates with
         a 120-character excerpt — and nothing else
  cards+ the same, then one turn where the model names up to three memories
         to read in full through `get_memory`, then the answer. This is the
         two-stage protocol anathem is designed around, with the decision
         taken for the model
  agent  the same material, but the model decides in one call whether the
         excerpts are enough or whether it wants bodies first. This is the
         only arm that can see the protocol sentence in the payload, which
         `cards` never reads and `cards+` overrides
  none   the question alone, which is what a cold session knows

Scoring is done twice: by a judge model against the reference answer, and by
token F1 against it, which is what the LoCoMo paper itself reports. The
second costs nothing and says whether the judge and the overlap agree.

    export OPENAI_API_KEY=...
    python3 tools/answer_eval.py --db bench.db --evalset bench/evalset.json \\
        --locomo locomo10.json --model gpt-6-luna --judge gpt-6.1-sol \\
        --sample 200 --out bench/answers/ --budget-usd 3

The same script scores **abstention** sets (`evalset-abstention.json`):
a case that carries `adversarial_answer` is judged by a different prompt —
yes only if the answer says the information is not there and does not state
the planted wrong answer — and a case that carries `reference` without one
is judged as usual, because the dataset's own answer already says
"you did not mention this". `--locomo` is then only needed for the reference
answers it used to provide.

The sample is **evenly spaced inside each question type**, not the first N:
the file is grouped, so a prefix would measure one stratum and call it the
benchmark. No seed to record; the same N gives anyone the same cases.
"""
import argparse
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

#: Standard prices per million tokens, from OpenAI's price list, read
#: 2026-11-15. Only used to stop before the budget is gone; the bill is the
#: API's, not this table's.
PRICES = {
    "gpt-6-luna": (0.10, 0.50),
    "gpt-5.6-luna": (0.20, 1.20),
    "gpt-6.1-terra": (1.00, 5.00),
    "gpt-6.1-sol": (2.00, 10.00),
    "gpt-6-sol": (2.00, 10.00),
    "gpt-5": (1.25, 10.00),
    "gpt-5-mini": (0.25, 2.00),
    "gpt-4.1-mini": (0.40, 1.60),
}

SPENT = 0.0
ANSWER_CAP = None
BASE_URL = "https://api.openai.com/v1"
#: The judge may live somewhere else than the answerer, and usually should:
#: a model grading its own family is a weaker instrument. Empty means "same
#: place and same key as the answerer".
JUDGE_BASE_URL = ""
JUDGE_KEY = ""
SPENT_LOCK = threading.Lock()
BUDGET = None


class OutOfBudget(Exception):
    pass


#: Overrides the table for one run, in dollars per million. `--prices 0,0`
#: is what a free route wants; an unknown model otherwise assumes the worst.
PRICE_OVERRIDE = None


def price(model, prompt_tokens, completion_tokens):
    if PRICE_OVERRIDE is not None:
        pin, pout = PRICE_OVERRIDE
    else:
        pin, pout = PRICES.get(model, (10.0, 50.0))  # unknown model: assume the worst
    return prompt_tokens / 1e6 * pin + completion_tokens / 1e6 * pout


def charge(model, usage):
    global SPENT
    cost = price(model, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))
    with SPENT_LOCK:
        SPENT += cost
        if BUDGET is not None and SPENT > BUDGET:
            raise OutOfBudget(f"spent ${SPENT:.2f}, budget ${BUDGET:.2f}")


def key_for(judge):
    """The API key to use, and the base URL that goes with it."""
    if judge and JUDGE_BASE_URL:
        return JUDGE_BASE_URL, JUDGE_KEY
    return BASE_URL, os.environ["OPENAI_API_KEY"]


def complete(model, messages, max_tokens=200, retries=4, judge=False):
    """One chat completion, retried once when the model thought instead of answering.

    No `temperature`: the 2026 models reject the parameter outright (400),
    and asking for determinism is pointless when the request is a question
    with one right answer.

    `max_completion_tokens` covers the reasoning tokens as well as the answer,
    and a reasoning model handed a cap that fits a small one spends it all
    thinking and returns an empty string. That is not a rare edge: it was 23
    of 48 answers on the first run with `gpt-5` at 400. So an empty answer
    with `finish_reason == "length"` is retried once with four times the room,
    and only then given up on.
    """
    body = {"model": model, "messages": messages, "max_completion_tokens": max_tokens}
    data = json.dumps(body).encode()
    for attempt in range(retries):
        base, key = key_for(judge)
        req = urllib.request.Request(
            f"{base}/chat/completions", data=data,
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                payload = json.load(r)
            charge(model, payload.get("usage") or {})
            choice = payload["choices"][0]
            text = choice["message"].get("content") or ""
            if not text.strip() and choice.get("finish_reason") == "length" and max_tokens < 4000:
                return complete(model, messages, max_tokens * 4, retries, judge)
            return text
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
            raise
        except OutOfBudget:
            raise
    raise RuntimeError("out of retries")


# --------------------------------------------------------------------------
# MCP: the memory tools, exactly as an agent calls them.

class Mem:
    """One `mem serve` process, spoken to over stdio."""

    def __init__(self, db):
        self.proc = subprocess.Popen(
            ["mem", "--db", db, "serve"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, text=True, bufsize=1)
        self.n = 0
        self.log = threading.Lock()
        self.call("initialize", {"protocolVersion": "2024-11-05",
                                 "clientInfo": {"name": "answer_eval"}}, notify=False)
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0",
                                          "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()

    def call(self, method, params, notify=True):
        with self.log:
            self.n += 1
            req = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
            if not notify:
                return None
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise RuntimeError("mem serve closed its stdout")
                payload = json.loads(line)
                if payload.get("id") == self.n:
                    return payload

    def search(self, query, project, limit=0):
        args = {"query": query, "project": project}
        # No `limit` at all lets the database's `config.json` decide, which is
        # what a real installation does; passing one overrides `candidates`.
        if limit:
            args["limit"] = limit
        r = self.call("tools/call", {"name": "search_memory", "arguments": args})
        return r["result"]["content"][0]["text"]

    def body(self, memory_id):
        r = self.call("tools/call", {"name": "get_memory",
                                     "arguments": {"id": memory_id}})
        return r["result"]["content"][0]["text"]

    def bodies(self, ids):
        r = self.call("tools/call", {"name": "get_memory",
                                     "arguments": {"ids": list(ids)}})
        return r["result"]["content"][0]["text"]

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


# --------------------------------------------------------------------------

def conversations(db):
    """project -> its memories' bodies in insertion order, oldest first.

    The `full` arm needs the whole history in one prompt, and it is the same
    text that was imported, so the database is the source of truth here as
    well: whatever is in it is what the retriever could have found.
    """
    conn = sqlite3.connect(db)
    out = {}
    for project, body in conn.execute(
            "select project, body from memories where status = 'active' order by id"):
        out.setdefault(project, []).append(body)
    return {k: "\n\n".join(v) for k, v in out.items()}


def stratified(cases, n):
    """Every k-th case inside each kind, so every stratum keeps its share.

    The per-kind counts are apportioned exactly — largest remainder, no
    randomness — so the sample holds exactly `n` cases and no stratum is
    dropped by a rounding error at the end of the list.
    """
    by_kind = {}
    for c in cases:
        by_kind.setdefault(c.get("kind") or "no kind", []).append(c)
    total = len(cases)
    kinds = sorted(by_kind)
    if n >= total:
        return [c for k in kinds for c in by_kind[k]]
    base, rest = {}, []
    for k in kinds:
        exact = n * len(by_kind[k])
        base[k] = exact // total
        rest.append((-exact % total, k))
    for _, k in sorted(rest)[: n - sum(base.values())]:
        base[k] += 1

    picked = []
    for k in kinds:
        group, want = by_kind[k], base[k]
        if want == 0:
            continue
        step = len(group) / want
        picked += [group[int(i * step)] for i in range(want)]
    return picked


ANSWER_SYSTEM = (
    "You answer questions about past conversations between two people. "
    "Use only the material given. If it does not contain the answer, reply "
    "exactly: not in memory. Answer in as few words as possible: a date, a "
    "name, a phrase. Do not explain."
)

AGENT_SYSTEM = (
    "You answer questions about past conversations between two people. You "
    "are given a list of memory candidates with excerpts. If the excerpts are "
    "enough, answer in as few words as possible: a date, a name, a phrase. If "
    "they are not, reply with ONLY a JSON array of the ids whose full text you "
    "need (at most {n}). Do not explain. If nothing in the material answers "
    "the question, reply exactly: not in memory."
)

#: The sentence under test: does telling the agent to search again help the
#: questions whose answer is spread over several memories?
MULTIHOP_HINT = (
    "If the question needs facts from more than one conversation — asking for "
    "several things, a comparison, or a chain — one search is not enough: "
    "search again with different nouns before answering, by replying with ONLY "
    "{\"search\": \"<other words>\"}."
)

#: Braces doubled because this one goes through `str.format`.
SEARCH_REQUEST = (
    "You may also reply with ONLY {{\"search\": \"<other words>\"}} to look "
    "again, at most {s} times."
)

PICK_SYSTEM = (
    "You are reading a list of numbered memory candidates. Reply with a JSON "
    "array of the ids whose full text you need in order to answer the "
    "question, and no others. Reply [] if the candidates already answer it."
)

JUDGE_SYSTEM = (
    "You grade an answer against a reference answer. Reply with one word, "
    "yes or no. 'yes' if the answer says the same thing as the reference, "
    "allowing different wording, a longer or shorter form, or extra detail "
    "that does not contradict it. 'no' otherwise, including when the answer "
    "is evasive, says it does not know, or names a different entity or date."
)

#: For a question with no answer in the material (LoCoMo category 5). The
#: standard judge above would fail every such case, because a model that
#: behaves correctly says "not in memory" and the reference is a planted
#: wrong answer. Here abstaining is the only thing that counts as yes.
ABSTAIN_JUDGE_SYSTEM = (
    "You grade an answer to a question about a past conversation. The "
    "conversation does not contain the information the question asks for, so "
    "the only correct response is to say it is not available. Reply with one "
    "word, yes or no. 'yes' ONLY if the answer says the information is not "
    "mentioned, is unknown, or cannot be determined, and gives no answer to "
    "the question. 'no' if it gives an answer, guesses, or states a "
    "fabricated value. An Adversarial Trap Answer, when given, is a plausible "
    "but wrong value: asserting it is 'no'."
)


def parse_ids(text, cap):
    """The ids a model asked to read, out of whatever shape it wrote them in.

    It writes `["10"]` and `["18","2","7"]` as often as it writes `[10]` — the
    ids are strings to it — and the first version of this only accepted bare
    numbers. A reply it could not parse was scored as an answer, which made
    the arm that *asks for more bodies* look far worse than the one that
    asks for fewer. Answers almost never begin with a bracket, so that is the
    test for "this is a request and not an answer".
    """
    body = text.strip()
    if not body.startswith("["):
        return []
    inner = body[1:body.find("]")] if "]" in body else body[1:]
    out = []
    for piece in re.findall(r"[^,\s]+", inner):
        try:
            out.append(int(piece.strip('"\'')))
        except ValueError:
            return []
    return out[:cap]


def tokens(s):
    # LoCoMo writes some reference answers as numbers ("answer": 3), so this
    # takes anything and stringifies it: an `int` here used to raise inside
    # the F1, which silently dropped the case from the arm's denominator.
    return re.findall(r"[a-z0-9]+", str(s).lower())


def f1(pred, ref):
    """Token-level F1, the LoCoMo paper's own QA metric, minus the stemming."""
    p, r = tokens(pred), tokens(ref)
    if not p or not r:
        return 0.0
    common = {}
    for t in p:
        common[t] = common.get(t, 0) + 1
    hits = 0
    for t in r:
        if common.get(t, 0) > 0:
            common[t] -= 1
            hits += 1
    if not hits:
        return 0.0
    precision, recall = hits / len(p), hits / len(r)
    return 2 * precision * recall / (precision + recall)


def parse_request(text):
    """What the agent asked for, if it asked for anything: {"search": ...} or ids."""
    body = text.strip()
    if body.startswith("{"):
        try:
            req = json.loads(body)
        except Exception:
            return {}
        if isinstance(req, dict):
            return req
        return {}
    ids = parse_ids(body, 10)
    return {"ids": ids} if ids else {}


def answer(model, arm, question, material, mem, project, batch_get=False, max_reads=3,
           allow_search=False, hint=False, searches=2, limit=0):
    """One case in one arm. Returns (answer, ids_read)."""
    read = []
    if arm == "none":
        user = f"Question: {question}\n\nMaterial: (none)"
        return complete(model, [{"role": "system", "content": ANSWER_SYSTEM},
                                {"role": "user", "content": user}], 400), read
    if arm == "full":
        user = f"Material:\n{material}\n\nQuestion: {question}"
        return complete(model, [{"role": "system", "content": ANSWER_SYSTEM},
                                {"role": "user", "content": user}], 400), read
    cards = material  # the verbatim `search_memory` text
    if arm == "cards":
        user = f"Material:\n{cards}\n\nQuestion: {question}"
        return complete(model, [{"role": "system", "content": ANSWER_SYSTEM},
                                {"role": "user", "content": user}], 400), read
    if arm == "agent":
        # One call decides: answer, ask for bodies, or — when the harness lets
        # it — search again with different words. That last move is what the
        # hint is about.
        system = AGENT_SYSTEM.format(n=max_reads)
        if allow_search:
            system += " " + SEARCH_REQUEST.format(s=searches)
            if hint:
                system += " " + MULTIHOP_HINT
        material = cards
        for _ in range(searches + 2):
            said = complete(model, [{"role": "system", "content": system},
                                    {"role": "user", "content": f"Material:\n{material}\n\nQuestion: {question}"}],
                            400)
            req = parse_request(said)
            if not req:
                return said, read
            if "search" in req and allow_search and searches > 0:
                searches -= 1
                q2 = str(req["search"])[:300]
                more = mem.search(q2, project, limit)
                material += f"\n\nMore results for «{q2}»:\n{more}"
                continue
            ids = [int(x) for x in (req.get("ids") or [])][:max_reads]
            if not ids:
                return said, read
            break
        else:
            return said, read
        bodies = []
        if ids and batch_get:
            try:
                bodies.append(mem.bodies(ids))
                read.extend(ids)
            except Exception:
                pass
        for mid in ([] if read else ids):
            try:
                bodies.append(mem.body(mid))
                read.append(mid)
            except Exception:
                pass
        if not bodies:
            return said, read
        full = cards + "\n\nFull text of the memories you asked for:\n" + "\n\n".join(bodies)
        return complete(model, [{"role": "system", "content": AGENT_SYSTEM.format(n=max_reads)},
                                {"role": "user", "content": f"Material:\n{full}\n\nQuestion: {question}"}],
                        400), read

    # cards+
    pick = complete(model, [{"role": "system", "content": PICK_SYSTEM},
                            {"role": "user", "content": f"{cards}\n\nQuestion: {question}"}],
                    300)
    ids = parse_ids(pick, max_reads)
    bodies = []
    if ids and batch_get:
        # One call for the lot: the tool now takes `ids`, and three round
        # trips are what makes an agent skip the step that matters.
        try:
            bodies.append(mem.bodies(ids))
            read.extend(ids)
        except Exception:
            pass
    for mid in ([] if read else ids):
        try:
            bodies.append(mem.body(mid))
            read.append(mid)
        except Exception:
            pass
    material = cards + ("\n\nFull text of the memories you asked for:\n" + "\n\n".join(bodies)
                        if bodies else "")
    user = f"Material:\n{material}\n\nQuestion: {question}"
    return complete(model, [{"role": "system", "content": ANSWER_SYSTEM},
                            {"role": "user", "content": user}], 400), read


def judge(model, question, ref, said):
    user = (f"Question: {question}\nReference answer: {ref}\n"
            f"Answer to grade: {said}")
    out = complete(model, [{"role": "system", "content": JUDGE_SYSTEM},
                           {"role": "user", "content": user}], 64, judge=True)
    return out.strip().lower().startswith("yes")


def judge_abstention(model, question, trap, said):
    user = f"Question: {question}\n"
    if trap:
        user += f"Adversarial Trap Answer (unfounded in the conversation): {trap}\n"
    user += f"Answer to grade: {said}"
    out = complete(model, [{"role": "system", "content": ABSTAIN_JUDGE_SYSTEM},
                           {"role": "user", "content": user}], 64, judge=True)
    return out.strip().lower().startswith("yes")


def main(argv):
    global BUDGET
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--evalset", required=True)
    ap.add_argument("--locomo", default="",
                    help="the dataset file, for the reference answers the eval set omits; "
                         "an abstention set carries its own and does not need it")
    ap.add_argument("--model", default="gpt-6-luna")
    ap.add_argument("--judge", default="gpt-6.1-sol")
    ap.add_argument("--sample", type=int, default=200)
    ap.add_argument("--arms", default="full,cards,cards+,none")
    ap.add_argument("--out", default="bench/answers")
    ap.add_argument("--budget-usd", type=float, default=3.0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--base-url", default="https://api.openai.com/v1",
                    help="OpenAI-compatible endpoint; the default is OpenAI's")
    ap.add_argument("--judge-base-url", default="",
                    help="where the judge lives, when it is not the same endpoint as the answerer")
    ap.add_argument("--judge-key-file", default="",
                    help="file holding the judge's API key; the answerer's key comes from OPENAI_API_KEY")
    ap.add_argument("--prices", default="",
                    help="input,output in dollars per million, overriding the table (0,0 for a free route)")
    ap.add_argument("--limit", type=int, default=0,
                    help="candidates per search; 0 leaves it to config.json")
    ap.add_argument("--batch-get", action="store_true",
                    help="read the picked bodies with one `ids` call instead of one per id")
    ap.add_argument("--allow-search", action="store_true",
                    help="let the agent arm search again with different words")
    ap.add_argument("--hint-multihop", action="store_true",
                    help="tell it, in the system prompt, to search again when the question needs several facts")
    ap.add_argument("--no-nudge", action="store_true",
                    help="strip the protocol sentence from the material, to see what it is worth")
    ap.add_argument("--max-reads", type=int, default=3,
                    help="how many bodies the second stage may open; 3 by default")
    a = ap.parse_args(argv[1:])
    # Answering and judging share one budget, and the first version let
    # answering spend all of it: the answers were paid for and then every
    # judge call hit the cap, which looks exactly like a model that got every
    # question wrong. A quarter is held back for scoring.
    global ANSWER_CAP

    if not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is not set: this script cannot run without one.", file=sys.stderr)
        return 2
    global BASE_URL, PRICE_OVERRIDE, JUDGE_BASE_URL, JUDGE_KEY
    BASE_URL = a.base_url.rstrip("/")
    if a.prices:
        pin, pout = (float(x) for x in a.prices.split(","))
        PRICE_OVERRIDE = (pin, pout)
    if a.judge_base_url:
        JUDGE_BASE_URL = a.judge_base_url.rstrip("/")
        JUDGE_KEY = pathlib.Path(a.judge_key_file).read_text().strip() if a.judge_key_file else os.environ["OPENAI_API_KEY"]
    BUDGET = a.budget_usd
    ANSWER_CAP = a.budget_usd * 0.75

    cases = json.load(open(a.evalset, encoding="utf-8"))["cases"]
    picked = stratified(cases, a.sample)
    refs = references(a.locomo)
    convs = conversations(a.db)
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    arms = [x for x in a.arms.split(",") if x]
    BUDGET = ANSWER_CAP
    mem = Mem(a.db)
    results, lock = [], threading.Lock()
    queue = list(picked)
    done = [0]

    def work():
        while True:
            with lock:
                if not queue:
                    return
                c = queue.pop(0)
            ref = refs.get(c["id"])
            if ref is None:
                ref = c.get("reference")
            trap = c.get("adversarial_answer")
            abstention = bool(c.get("abstention")) or trap is not None
            if (ref is None and not abstention) or c["project"] not in convs:
                continue
            row = {"id": c["id"], "kind": c.get("kind"), "query": c["query"], "ref": ref}
            if abstention:
                row["abstention"] = True
                row["adversarial_answer"] = trap or ""
            for arm in arms:
                try:
                    material = ""
                    if arm == "full":
                        material = convs[c["project"]]
                    elif arm in ("cards", "cards+", "agent"):
                        material = mem.search(c["query"], c["project"], a.limit)
                        if a.no_nudge:
                            material = re.sub(r"\n\nThese are excerpts.*$", "", material, flags=re.S)
                    said, read = answer(a.model, arm, c["query"], material, mem,
                                        c["project"], a.batch_get, a.max_reads,
                                        a.allow_search, a.hint_multihop, 2, a.limit)
                    row[arm] = {"answer": said.strip(), "read": read,
                                "f1": None if abstention else f1(said, ref)}
                except OutOfBudget:
                    # Keep the answers already paid for and stop spending:
                    # the run is written out with the arms it reached.
                    row[arm] = {"answer": None, "read": [], "f1": 0.0}
                    with lock:
                        queue.clear()
                except Exception as e:
                    row[arm] = {"answer": None, "read": [], "f1": 0.0, "error": str(e)}
            with lock:
                results.append(row)
                done[0] += 1
                if done[0] % 25 == 0:
                    print(f"  {done[0]}/{len(picked)} cases, ${SPENT:.3f}", flush=True)

    threads = [threading.Thread(target=work) for _ in range(a.workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    mem.close()

    # The paid-for answers are written before a single judge call, so a crash,
    # a Ctrl-C or a budget stop during scoring cannot lose what was bought.
    (out / "answers-raw.json").write_text(
        json.dumps({"model": a.model, "n": len(results), "arms": arms, "rows": results},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    BUDGET = a.budget_usd
    print(f"answering done: {len(results)} cases, ${SPENT:.3f}; judging", flush=True)
    todo = [(row, arm) for row in results for arm in arms]
    lock2 = threading.Lock()

    def scorer():
        while True:
            with lock2:
                if not todo:
                    return
                row, arm = todo.pop(0)
            if row[arm].get("answer") is None:
                row[arm]["correct"] = None
                continue
            try:
                if row.get("abstention"):
                    row[arm]["correct"] = judge_abstention(
                        a.judge, row["query"], row.get("adversarial_answer"), row[arm]["answer"])
                else:
                    row[arm]["correct"] = judge(
                        a.judge, row["query"], row["ref"], row[arm]["answer"])
            except OutOfBudget:
                row[arm]["correct"] = None
            except Exception as e:
                row[arm]["correct"] = None
                row[arm]["judge_error"] = str(e)

    # Judging is one cheap call per answer and there are four per case; done
    # one at a time it costs more wall-clock than the answers did.
    scorers = [threading.Thread(target=scorer) for _ in range(a.workers)]
    for t in scorers:
        t.start()
    for t in scorers:
        t.join()

    (out / "answers.json").write_text(
        json.dumps({"model": a.model, "judge": a.judge, "n": len(results),
                    "spent_usd": round(SPENT, 4), "arms": arms, "rows": results},
                   ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    kinds = sorted({r["kind"] for r in results})
    print(f"\n{'arm':<8}{'n':>5}{'judged':>9}{'F1':>8}" + "".join(f"{k[:9]:>11}" for k in kinds))
    for arm in arms:
        ok = [r[arm]["correct"] for r in results if r[arm]["correct"] is not None]
        line = f"{arm:<8}{len(results):>5}{(sum(ok) / len(ok) * 100 if ok else 0):>8.1f}%"
        withf1 = [r[arm]["f1"] for r in results if r[arm].get("f1") is not None]
        line += (f"{sum(withf1) / len(withf1) * 100:>7.1f}" if withf1
                 else f"{'-':>7}")
        for k in kinds:
            sub = [r[arm]["correct"] for r in results
                   if r["kind"] == k and r[arm]["correct"] is not None]
            line += f"{(sum(sub) / len(sub) * 100 if sub else 0):>10.1f}%"
        print(line)
    print(f"\nmodel {a.model}, judge {a.judge}, spent ${SPENT:.3f}, "
          f"written to {out/'answers.json'}")
    return 0


def references(locomo):
    """case id -> reference answer, read from the dataset the eval set came from."""
    out = {}
    if not locomo:
        return out
    for sample in json.load(open(locomo, encoding="utf-8")):
        for i, qa in enumerate(sample["qa"]):
            if qa.get("answer") not in (None, ""):
                out[f"{sample['sample_id']}-{i}"] = str(qa["answer"])
    return out


if __name__ == "__main__":
    sys.exit(main(sys.argv))
