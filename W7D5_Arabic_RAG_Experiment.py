import glob
import json
import os
import chromadb
from pypdf import PdfReader


# اضبط إعدادات "قبل" و"بعد" حسب السبب اللي اخترت تختبره
BEFORE_CONFIG = {
    "label": "BEFORE_BASELINE",
    "chunk_size": 500,
    "overlap": 80,
    "top_k": 4,
    "system_prompt": """أنت مساعد يعتمد على السياق المرفق. أجب من السياق فقط، وإذا لم تجد الإجابة فقل "مش موجود في المستند"، واذكر (المصدر: <الملف>، صفحة <الصفحة>).""",
}

AFTER_CONFIG = {
    "label": "AFTER_EXPERIMENT",
    "chunk_size": 700,
    "overlap": 120,
    "top_k": 5,
    "system_prompt": """أنت مساعد بحثي دقيق جداً. اعتمد حصرياً على المقاطع المرفقة في Context للإجابة عن السؤال باللغة العربية الواضحة.
- إذا لم تكن المعلومة مذكورة صراحةً في Context، اكتب بالحرف: "مش موجود في المستند" دون أي إضافة أو تخمين.
- عند وجود الإجابة، اختم بـ: (المصدر: <اسم الملف>، صفحة <رقم الصفحة>).""",
}

ARABIC_10_QUERIES = [
    "ما هو الموضوع الرئيسي أو الهدف الأساسي من هذا المستند؟",
    "لخّص أبرز المفاهيم والأفكار الواردة في المستند.",
    "ما هي البنية أو المعمارية أو النظام المذكور في المستند؟",
    "كيف يتم تنظيم البيانات أو العناصر أو الكيانات؟",
    "ما هي أبرز التحديات أو القيود أو المفاضلات المذكورة؟",
    "ما هي الأساليب أو الخطوات أو آليات العمل الموضحة؟",
    "ما هي الأمثلة أو حالات الاستخدام المقدمة؟",
    "ما هي القواعد أو الضوابط أو أفضل الممارسات المذكورة؟",
    "كيف يتم التعامل مع الأداء أو الفهرسة أو الاستعلام؟",
    "ما هي الخلاصات أو التوصيات الختامية؟",
]


def find_pdf(search_dirs: list[str] | None = None) -> str:
    for d in search_dirs or [".", "..", "../.."]:
        pdfs = sorted(glob.glob(os.path.join(d, "*.pdf")))
        if pdfs:
            return pdfs[0]
    raise FileNotFoundError("لم يتم العثور على ملف PDF.")


def extract_pages(pdf_path: str) -> list[tuple[int, str]]:
    reader = PdfReader(pdf_path)
    pages = []
    for idx, page in enumerate(reader.pages, start=1):
        text = " ".join((page.extract_text() or "").split())
        if text:
            pages.append((idx, text))
    if not pages:
        raise ValueError("ملف PDF لا يحتوي على نص قابل للاستخراج.")
    return pages


def chunk_text(text: str, chunk_size: int, overlap: int) -> list[str]:
    chunks = []
    start = 0
    step = max(chunk_size - overlap, 1)
    while start < len(text):
        end = min(start + chunk_size, len(text))
        part = text[start:end].strip()
        if part:
            chunks.append(part)
        if end >= len(text):
            break
        start += step
    return chunks


def call_llm(system_prompt: str, user_prompt: str) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return "[GEMINI_API_KEY غير مضبوط - راجع المقاطع المسترجعة أو اضبط المفتاح]"
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.1,
            ),
        )
        return (resp.text or "").strip()
    except Exception as exc:
        return f"[خطأ أثناء استدعاء النموذج]: {exc}"


def run_suite(pages: list[tuple[int, str]], source_name: str, cfg: dict) -> list[dict]:
    ids, docs, metas = [], [], []
    c_idx = 0
    for page_num, text in pages:
        for piece in chunk_text(text, cfg["chunk_size"], cfg["overlap"]):
            ids.append(f"{cfg['label']}_{c_idx}")
            docs.append(piece)
            metas.append({"source": source_name, "page": page_num, "chunk_id": c_idx})
            c_idx += 1

    client = chromadb.Client()
    col_name = f"w7d5_{cfg['label'].lower()}"
    try:
        client.delete_collection(name=col_name)
    except Exception:
        pass
    col = client.create_collection(name=col_name)
    col.add(ids=ids, documents=docs, metadatas=metas)

    results = []
    for q_num, q in enumerate(ARABIC_10_QUERIES, start=1):
        res = col.query(query_texts=[q], n_results=cfg["top_k"])
        r_docs = res["documents"][0] if res.get("documents") and res["documents"][0] else []
        r_metas = res["metadatas"][0] if res.get("metadatas") and res["metadatas"][0] else []
        r_dists = res["distances"][0] if res.get("distances") and res["distances"][0] else []

        ctx = "\n\n".join(
            f"[مقطع {i} | ملف: {m.get('source')} | صفحة: {m.get('page')}]\n{d}"
            for i, (d, m) in enumerate(zip(r_docs, r_metas), start=1)
        )
        prompt = f"السياق:\n{ctx}\n\nالسؤال:\n{q}"
        ans = call_llm(cfg["system_prompt"], prompt)

        top_m = r_metas[0] if r_metas else {}
        top_d = r_dists[0] if r_dists else None
        results.append(
            {
                "q_num": q_num,
                "question": q,
                "answer": ans,
                "top_source": top_m.get("source"),
                "top_page": top_m.get("page"),
                "top_distance": round(float(top_d), 4) if isinstance(top_d, (int, float)) else None,
            }
        )
    return results


def main():
    pdf_path = find_pdf()
    source_name = os.path.basename(pdf_path)
    pages = extract_pages(pdf_path)

    before_res = run_suite(pages, source_name, BEFORE_CONFIG)
    after_res = run_suite(pages, source_name, AFTER_CONFIG)

    comparison = []
    for b, a in zip(before_res, after_res):
        comparison.append(
            {
                "q_num": b["q_num"],
                "question": b["question"],
                "before": b,
                "after": a,
            }
        )
        print(f"Q{b['q_num']:02d}: {b['question']}")
        print(f"  [قبل] {b['answer']} | (ص.{b['top_page']}, dist={b['top_distance']})")
        print(f"  [بعد] {a['answer']} | (ص.{a['top_page']}, dist={a['top_distance']})")
        print("-" * 70)

    with open("w7d5_arabic_comparison.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "source": source_name,
                "before_config": BEFORE_CONFIG,
                "after_config": AFTER_CONFIG,
                "comparison": comparison,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
    print("\nتم حفظ المقارنة في w7d5_arabic_comparison.json")


if __name__ == "__main__":
    main()
