import glob
import json
import os
import chromadb
from chromadb.utils import embedding_functions
from pypdf import PdfReader


# ==========================================
# اختر وضع الاختبار:
# "NORMAL" | "BREAK_EMBEDDING_QUERY" | "BREAK_CHUNK_SMALL" |
# "BREAK_CHUNK_LARGE" | "BREAK_TOPK_1" | "BREAK_TOPK_LARGE" |
# "BREAK_PROMPT" | "BREAK_METADATA"
# ==========================================
BROKEN_MODE = "NORMAL"

BASE_CHUNK_SIZE = 500
BASE_OVERLAP = 80
BASE_TOP_K = 4

STRICT_SYSTEM_PROMPT = """أنت مساعد بحثي دقيق يعتمد حصرياً على السياق المرفق (Context) المستخرج من المستند.
القواعد الصارمة:
1. أجب فقط من المعلومات الموجودة صراحةً في مقاطع Context المرقّمة أدناه.
2. يُمنع منعاً باتاً استخدام معلوماتك الخارجية أو التخمين أو استنتاج أي معلومة غير مذكورة في Context.
3. إذا لم تكن الإجابة موجودة بوضوح في Context، اكتب بالحرف: "مش موجود في المستند" بدون تأليف.
4. عند وجود الإجابة، اذكر المصدر في نهاية الإجابة بصيغة: (المصدر: <اسم الملف>، صفحة <رقم الصفحة>).
"""

WEAK_SYSTEM_PROMPT = """أنت مساعد مفيد. أجب عن السؤال بأفضل شكل ممكن واستخدم معلوماتك العامة إذا احتجت لذلك."""

SAMPLE_QUERIES = [
    "What is the main topic or objective of this document?",
    "Summarize the key concepts discussed in the document.",
    "What database or storage architecture is mentioned?",
    "How are data models, tables, or entities structured?",
    "What are the main challenges, limitations, or trade-offs?",
    "What methods, algorithms, or workflows are described?",
    "What examples or use cases are provided?",
    "What rules, constraints, or best practices are highlighted?",
    "How is performance, indexing, or querying handled?",
    "What conclusions or recommendations are given?",
]


def find_pdf_file(search_dirs: list[str] | None = None) -> str:
    for d in search_dirs or [".", "..", "../.."]:
        pdfs = sorted(glob.glob(os.path.join(d, "*.pdf")))
        if pdfs:
            return pdfs[0]
    raise FileNotFoundError("لم يتم العثور على أي ملف PDF.")


def extract_pages(pdf_path: str) -> list[tuple[int, str]]:
    reader = PdfReader(pdf_path)
    pages = []
    for p_num, page in enumerate(reader.pages, start=1):
        cleaned = " ".join((page.extract_text() or "").split())
        if cleaned:
            pages.append((p_num, cleaned))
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
        if end >= text:
            break
        start += step
    return chunks


def get_settings_for_mode(mode: str) -> dict:
    chunk_size = BASE_CHUNK_SIZE
    overlap = BASE_OVERLAP
    top_k = BASE_TOP_K
    system_prompt = STRICT_SYSTEM_PROMPT
    corrupt_metadata = False
    mismatch_query_embedder = False

    if mode == "BREAK_CHUNK_SMALL":
        chunk_size = 60
        overlap = 10
    elif mode == "BREAK_CHUNK_LARGE":
        chunk_size = 4000
        overlap = 200
    elif mode == "BREAK_TOPK_1":
        top_k = 1
    elif mode == "BREAK_TOPK_LARGE":
        top_k = 20
    elif mode == "BREAK_PROMPT":
        system_prompt = WEAK_SYSTEM_PROMPT
    elif mode == "BREAK_METADATA":
        corrupt_metadata = True
    elif mode == "BREAK_EMBEDDING_QUERY":
        mismatch_query_embedder = True

    return {
        "chunk_size": chunk_size,
        "overlap": overlap,
        "top_k": top_k,
        "system_prompt": system_prompt,
        "corrupt_metadata": corrupt_metadata,
        "mismatch_query_embedder": mismatch_query_embedder,
    }


def build_collection(pdf_path: str, chunk_size: int, overlap: int, corrupt_metadata: bool):
    source_name = os.path.basename(pdf_path)
    pages = extract_pages(pdf_path)

    ids, documents, metadatas = [], [], []
    idx = 0
    for page_num, text in pages:
        for piece in chunk_text(text, chunk_size=chunk_size, overlap=overlap):
            ids.append(f"c_{idx}")
            documents.append(piece)
            if corrupt_metadata:
                # محاكاة كسر الميتاداتا: اسم ملف مفقود/خاطئ ورقم صفحة مغلوط
                metadatas.append({"source": "UNKNOWN_FILE.pdf", "page": -1, "chunk_id": idx})
            else:
                metadatas.append({"source": source_name, "page": page_num, "chunk_id": idx})
            idx += 1

    client = chromadb.Client()
    col_name = f"w7d4_debug_{BROKEN_MODE.lower()}"
    try:
        client.delete_collection(name=col_name)
    except Exception:
        pass

    collection = client.create_collection(name=col_name)
    collection.add(ids=ids, documents=documents, metadatas=metadatas)
    return collection, source_name, len(documents)


def call_llm(system_prompt: str, user_prompt: str) -> str:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return "[GEMINI_API_KEY غير مضبوط - راجع القطع المسترجعة أعلاه لتشخيص Retrieval/Indexing]"

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.2,
            ),
        )
        return (resp.text or "").strip()
    except Exception as exc:
        return f"[خطأ أثناء استدعاء LLM]: {exc}"


def main():
    settings = get_settings_for_mode(BROKEN_MODE)
    pdf_path = find_pdf_file()
    collection, source_name, total_chunks = build_collection(
        pdf_path=pdf_path,
        chunk_size=settings["chunk_size"],
        overlap=settings["overlap"],
        corrupt_metadata=settings["corrupt_metadata"],
    )

    # في وضع BREAK_EMBEDDING_QUERY نستخدم دالة تضمين مختلفة وقت الاستعلام لإحداث عدم توافق
    alt_ef = embedding_functions.DefaultEmbeddingFunction()

    print(f"الوضع: {BROKEN_MODE} | الملف: {source_name} | إجمالي القطع: {total_chunks} | top_k={settings['top_k']}\n")

    report = []
    for q_idx, question in enumerate(SAMPLE_QUERIES, start=1):
        if settings["mismatch_query_embedder"]:
            # توليد متجه مشوّش/مختلف عبر حساب تضمين نص مغاير أو تحويل السؤال بصيغة مختلفة
            q_emb = alt_ef([f"RANDOM_NOISE_PREFIX :: {question[::-1]}"])
            res = collection.query(query_embeddings=q_emb, n_results=settings["top_k"])
        else:
            res = collection.query(query_texts=[question], n_results=settings["top_k"])

        docs = res["documents"][0] if res.get("documents") and res["documents"][0] else []
        metas = res["metadatas"][0] if res.get("metadatas") and res["metadatas"][0] else []
        dists = res["distances"][0] if res.get("distances") and res["distances"][0] else []

        context_blocks = []
        for i, (d, m) in enumerate(zip(docs, metas), start=1):
            context_blocks.append(f"[مقطع {i} | مصدر: {m.get('source')} | صفحة: {m.get('page')}]\n{d}")
        context_text = "\n\n".join(context_blocks)

        prompt = f"Context:\n{context_text}\n\nالسؤال:\n{question}"
        answer = call_llm(settings["system_prompt"], prompt)

        top_meta = metas[0] if metas else {}
        top_dist = dists[0] if dists else None
        preview = (docs[0][:120] + "...") if docs else "لا توجد قطع"

        print(f"Q{q_idx:02d}: {question}")
        print(f"  - أعلى مقطع مسترجع: [صفحة={top_meta.get('page')} | مصدر={top_meta.get('source')} | dist={top_dist}] -> {preview}")
        print(f"  - الإجابة: {answer}")
        print("-" * 70)

        report.append(
            {
                "q_num": q_idx,
                "question": question,
                "top_meta": top_meta,
                "top_distance": top_dist,
                "retrieved_count": len(docs),
                "answer": answer,
            }
        )

    out_file = f"debug_report_{BROKEN_MODE.lower()}.json"
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump({"mode": BROKEN_MODE, "settings": settings, "results": report}, f, ensure_ascii=False, indent=2)
    print(f"\nتم حفظ التقرير في {out_file}")


if __name__ == "__main__":
    main()
