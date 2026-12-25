"""In-memory section-level BM25 for the small, local Markdown corpus."""

import math
import re
from collections import Counter
from pathlib import Path


def words(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def terms(text):
    return [word[:5] if len(word) > 5 and re.match(r"[а-я]", word) else word for word in words(text)]


class Retriever:
    def __init__(self, paths):
        self.sections = []
        for value in paths:
            path = Path(value)
            document = path.read_text(encoding="utf-8")
            for match in re.finditer(r"^## (.+)\n([\s\S]*?)(?=^## |\Z)", document, re.M):
                title, text = match.group(1).strip(), match.group(2).strip()
                self.sections.append({"id": f"{path.name}#{'-'.join(words(title))}", "title": title, "text": text[:2200]})
        self.counts = [Counter(terms(s["title"] + " " + s["text"])) for s in self.sections]
        self.df = Counter(term for count in self.counts for term in count)
        self.avg = sum(sum(count.values()) for count in self.counts) / max(len(self.counts), 1) or 1

    def search(self, query):
        query_terms = set(terms(query)) - set(terms("для или это чем что как где какой какая какие ваш мне можно нужно есть"))
        scores = []
        for section, count in zip(self.sections, self.counts, strict=True):
            denominator = 1.2 * (0.25 + 0.75 * sum(count.values()) / self.avg)
            score = sum(math.log1p((len(self.sections) - self.df[t] + 0.5) / (self.df[t] + 0.5))
                        * 2.2 * count[t] / (count[t] + denominator) for t in query_terms if count[t])
            title_terms = set(terms(section["title"]))
            score += 2 * len(query_terms & title_terms)
            if score:
                scores.append((score, section))
        ranked = sorted(scores, key=lambda pair: -pair[0])
        return [section for score, section in ranked[:3] if score >= ranked[0][0] * 0.32]
