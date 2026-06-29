# realquiz.py
# Run with: python realquiz.py

import json
import time
import os
import urllib.request

BASE_URL = "https://realquiz.net/api/v1"
OUTPUT_FILE = "question-bank.json"
DELAY_SECONDS = 0.3
BATCHES_PER_CATEGORY = 10

# Browser-like headers to avoid 403 blocks
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://realquiz.net",
    "Referer": "https://realquiz.net/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
}

def post_api(endpoint, body):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}{endpoint}",
        data=data,
        headers=HEADERS,
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=15) as res:
        return json.loads(res.read().decode("utf-8"))

def get_categories():
    res = post_api("/get_categories", {})
    return res.get("data", [])

def fetch_questions(category_id=None):
    body = {}
    if category_id is not None:
        body["category_id"] = category_id
    res = post_api("/fetch_quiz", body)
    data = res.get("data", [])
    return data if isinstance(data, list) else []

def resolve_correct_answer(q):
    try:
        res = post_api("/check_answer", {
            "id": "",
            "quiz_id": q["id"],
            "user_id": 0,
            "user_answer": q["choices"][0] if q["choices"] else "",
            "time_spend": 5,
            "sub_category": q.get("sub_category", ""),
        })
        d = res.get("data")
        if d and isinstance(d.get("answer"), str) and d["answer"]:
            return {"answer": d["answer"], "explanation": d.get("remark", "")}
    except Exception:
        pass
    return None

def load_existing():
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                bank = json.load(f)
            if isinstance(bank, list):
                seen_ids = {e["id"] for e in bank}
                print(f"Resuming — {len(bank)} questions already collected.\n")
                return bank, seen_ids
        except Exception:
            pass
    return [], set()

def save(bank):
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(bank, f, indent=2, ensure_ascii=False)

def main():
    print("=== RealQuiz Question Bank Builder ===\n")

    bank, seen_ids = load_existing()

    print("Fetching categories...")
    categories = get_categories()
    print(f"Found {len(categories)} categories:")
    for c in categories:
        print(f"  {c['category']} ({c.get('count', '?')} questions on site)")
    print()

    for cat in categories:
        print(f"\n[Category] {cat['category']} (id={cat['id']})")

        for batch in range(1, BATCHES_PER_CATEGORY + 1):
            print(f"  Batch {batch}/{BATCHES_PER_CATEGORY} — ", end="", flush=True)

            try:
                questions = fetch_questions(cat["id"])
            except Exception as e:
                print(f"fetch failed: {e}")
                time.sleep(1.5)
                continue

            new_qs = [q for q in questions if q["id"] not in seen_ids]
            print(f"{len(new_qs)} new out of {len(questions)}")

            for i, q in enumerate(new_qs):
                seen_ids.add(q["id"])
                preview = q["question"][:55]
                print(f"    [{i+1}/{len(new_qs)}] #{q['id']}: {preview}... ", end="", flush=True)

                result = resolve_correct_answer(q)

                if result:
                    bank.append({
                        "id": q["id"],
                        "category": q.get("category_name", ""),
                        "subCategory": q.get("sub_category", ""),
                        "difficulty": q.get("levels", ""),
                        "question": q["question"],
                        "choices": q["choices"],
                        "correctAnswer": result["answer"],
                        "correctIndex": q["choices"].index(result["answer"])
                                        if result["answer"] in q["choices"] else -1,
                        "explanation": result["explanation"],
                    })
                    print(f'OK  "{result["answer"]}"')
                else:
                    print("SKIP (no answer)")

                time.sleep(DELAY_SECONDS)

            save(bank)
            time.sleep(0.4)

    save(bank)

    print(f"\n{'='*40}")
    print(f"Done! Total questions collected: {len(bank)}")
    print(f"Saved to: {OUTPUT_FILE}")

    by_category = {}
    for e in bank:
        by_category[e["category"]] = by_category.get(e["category"], 0) + 1
    print("\nBreakdown by category:")
    for cat, count in by_category.items():
        print(f"  {cat}: {count} questions")

if __name__ == "__main__":
    main()