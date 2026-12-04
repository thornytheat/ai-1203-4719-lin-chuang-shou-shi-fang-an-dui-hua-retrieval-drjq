from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Sequence

from clinical_trial_rag.dialog_coref_tracker.service import (
    build_normalized_char_map,
    tokenize_with_offsets,
)
from clinical_trial_rag.protocol_amend_vault.contracts import ProtocolAmendment, ProtocolClause

from .contracts import ChangeImpactReport, ConditionChange

# ---------------------------------------------------------------------------
# 筛选条件概念词典：把中英混排、同义改写的筛选条件归一到稳定概念 ID。
# 顺序敏感：更具体的模式放在前面，先匹配先收录（全部命中都会保留用于锚点）。
# ---------------------------------------------------------------------------
CONCEPT_PATTERNS: tuple[tuple[str, str, str], ...] = (
    # (regex on NFKC/lower normalized text, concept_id, domain)
    (r"egfr|肌酐清除率|肌酐廓清|cockcroft", "egfr", "ELIGIBILITY"),
    (r"血清肌酐|血肌酐", "serum_creatinine", "ELIGIBILITY"),
    (r"总胆红素|胆红素", "total_bilirubin", "ELIGIBILITY"),
    (r"\balt/ast\b|\balt\b|\bast\b|转氨酶", "alt_ast", "ELIGIBILITY"),
    (r"ecog|体能评分|体能状态", "ecog", "ELIGIBILITY"),
    (r"lvef|左室射血分数|射血分数", "lvef", "ELIGIBILITY"),
    (r"nt-probnp|ntprobnp|bnp|脑钠肽", "ntprobnp", "ELIGIBILITY"),
    (r"血钾|高钾血症|钾离子", "potassium", "ELIGIBILITY"),
    (r"年龄", "age", "ELIGIBILITY"),
    (r"脑转移|中枢神经转移|颅内转移", "brain_metastasis", "ELIGIBILITY"),
    (r"免疫检查点抑制剂|检查点抑制剂|抗\s*pd-?1|pd-?l1|pd1", "ici_checkpoint", "ELIGIBILITY"),
    (r"洗脱期|洗脱", "washout", "ELIGIBILITY"),
    (r"泼尼松|强的松|糖皮质激素|激素", "steroid", "ELIGIBILITY"),
    (r"放疗|放射治疗", "radiotherapy", "ELIGIBILITY"),
    (r"预期生存期|生存期", "survival", "ELIGIBILITY"),
    (r"组织学确诊|病理确诊|nsclc|非小细胞肺癌|iiib|iiic", "diagnosis_nsclc", "ELIGIBILITY"),
    (r"知情同意", "informed_consent", "ELIGIBILITY"),
    (r"nyha|心功能", "nyha", "ELIGIBILITY"),
    (r"窦性心律|房颤|心房颤动", "cardiac_rhythm", "ELIGIBILITY"),
    (r"ctdna|mrd|vaf|液体活检", "ctdna_mrd", "ELIGIBILITY"),
    (r"乙肝|hbsag|hbv|丙肝|hcv|活动性肝炎|肝炎", "hepatitis", "ELIGIBILITY"),
    (r"心肌梗死|心梗|心力衰竭|心衰", "cardiac_history", "ELIGIBILITY"),
    (r"eGFR 公式|ckd-epi", "egfr_formula", "ELIGIBILITY"),
    # 程序性条款（非入排筛选条件）：即使正文修订也不应触发“旧版漏排除”暂缓。
    (r"安慰剂|避光|输液袋|iwrs|药盒|配药|输注|注射液|批号|药师", "pharmacy_ops", "OPERATIONAL"),
    (r"揭盲|解盲|盲底|随机表|分组对照|dsmb|监查|期中分析", "blinding_ops", "OPERATIONAL"),
)

#: 通用医学/流程词，不作为条件变更的区分性锚点。
GENERIC_ANCHOR_TOKENS = frozenset(
    {
        "要求", "条件", "标准", "入选", "排除", "筛选", "入组", "受试者", "患者", "病人",
        "签署", "知情", "同意", "临床", "试验", "研究", "方案", "最新", "修订", "伦理",
        "备案", "我们", "中心", "请问", "一下", "这个", "那个", "上述", "该指", "指标",
        "情况", "进行", "接受", "治疗", "允许", "不得", "或者", "以及", "存在", "需要",
        "每日", "等效", "剂量", "公式", "估算", "调整", "下限", "上限", "复核", "复查",
        "相关", "具体", "什么", "多少", "是多少", "阈值", "是否", "可以", "能够",
        "随机", "分组", "对照", "批准", "生效", "版本", "新版", "旧版", "追问",
    }
)

_THRESHOLD_RE = re.compile(
    r"(?P<op>≥|≤|>=|<=|>|＜|<|±|~|～)?"
    r"\s*(?P<num>\d+(?:\.\d+)?)"
    r"(?:\s*[-–—~～]\s*(?P<num2>\d+(?:\.\d+)?))?"
    r"\s*(?P<unit>×\s*uln|μmol/l|umol/l|mmol/l|ml/min(?:/1\.73m2)?|pg/ml|mg/dl|mg|"
    r"%|周内|周|天|岁|分|年|例)?"
    r"",
    re.IGNORECASE,
)

_SPLIT_RE = re.compile(r"[；;。\n\r]+")
_ATOM_SPLIT_RE = re.compile(r"[，,、（）()]|(?:并且|以及|或者|且|或|同时)")

#: 条款 section → 域默认值（原子本身无概念命中时继承）。
_OPERATIONAL_SECTION_KEYWORDS = ("药房", "配药", "盲态", "期中", "监查", "揭盲", "随机", "编码")
_ELIGIBILITY_SECTION_KEYWORDS = ("入选", "排除", "纳入", "筛选", "入组", "探索", "队列")


def section_domain(section: str) -> str:
    text = str(section or "")
    if any(keyword in text for keyword in _OPERATIONAL_SECTION_KEYWORDS):
        return "OPERATIONAL"
    return "ELIGIBILITY"


@dataclass(frozen=True)
class ConditionAtom:
    text: str
    concepts: tuple[str, ...]
    domains: tuple[str, ...]
    value_signatures: tuple[str, ...]
    anchor_terms: tuple[str, ...]
    inherited_domain: str = "ELIGIBILITY"

    @property
    def primary_concept(self) -> str | None:
        for concept, domain in zip(self.concepts, self.domains):
            if domain == "ELIGIBILITY":
                return concept
        return self.concepts[0] if self.concepts else None

    @property
    def domain(self) -> str:
        if any(d == "ELIGIBILITY" for d in self.domains):
            return "ELIGIBILITY"
        if any(d == "OPERATIONAL" for d in self.domains):
            return "OPERATIONAL"
        return self.inherited_domain


def normalize_text(text: str) -> str:
    """NFKC + 大小写 + 全角符号归一，与检索分词保持同一归一管线。"""
    return build_normalized_char_map(str(text)).normalized_text


def detect_concepts(normalized: str) -> tuple[tuple[str, str], ...]:
    found: list[tuple[str, str]] = []
    for pattern, concept_id, domain in CONCEPT_PATTERNS:
        if re.search(pattern, normalized, flags=re.IGNORECASE):
            found.append((concept_id, domain))
    return tuple(found)


def extract_value_signatures(text: str) -> tuple[str, ...]:
    """Extract criterion value signatures.

    Bare identifier numbers (``PD-1``, ``A-301``, ``MRD-2027``) are ignored:
    a real filter threshold must carry a comparator, a unit, or a range endpoint.
    """
    sigs: list[str] = []
    for match in _THRESHOLD_RE.finditer(text):
        num = match.group("num")
        if not num:
            continue
        op = match.group("op")
        num2 = match.group("num2")
        unit = (match.group("unit") or "").replace(" ", "").lower().replace("×", "x")
        if unit == "周内":
            unit = "周"
        if not (op or unit or num2):
            continue
        if num2:
            value = f"range:{num}-{num2}"
        else:
            value = f"{op or '='}:{num}"
        sig = f"{value}@{unit}" if unit else value
        if sig not in sigs:
            sigs.append(sig)
    return tuple(sorted(sigs))


def content_anchor_terms(text: str) -> tuple[str, ...]:
    terms: list[str] = []
    for span in tokenize_with_offsets(text, include_cjk_bigrams=True):
        tok = span.normalized_token
        if span.kind in {"latin_or_num"} and re.fullmatch(r"\d+(?:\.\d+)?", tok):
            continue
        if span.kind == "cjk_phrase":
            # 整段中文短语本身也作为锚点（如“脑转移”），去重后保留。
            if tok not in GENERIC_ANCHOR_TOKENS and tok not in terms:
                terms.append(tok)
            continue
        if span.kind == "cjk_bigram" and tok in GENERIC_ANCHOR_TOKENS:
            continue
        if tok and tok not in terms:
            terms.append(tok)
    return tuple(terms)


def split_condition_atoms(clause_text: str, section: str = "") -> tuple[ConditionAtom, ...]:
    normalized = normalize_text(clause_text)
    inherited = section_domain(section)
    atoms: list[ConditionAtom] = []
    for segment in _SPLIT_RE.split(normalized):
        segment = segment.strip()
        if not segment:
            continue
        for raw_part in _ATOM_SPLIT_RE.split(segment):
            part = raw_part.strip(" ：:的者，,（）()")
            if len(part) < 2:
                continue
            concepts = detect_concepts(part)
            atoms.append(
                ConditionAtom(
                    text=part,
                    concepts=tuple(c for c, _ in concepts),
                    domains=tuple(d for _, d in concepts),
                    value_signatures=extract_value_signatures(part),
                    anchor_terms=content_anchor_terms(part),
                    inherited_domain=inherited,
                )
            )
    return tuple(atoms)


def _atom_key(atom: ConditionAtom) -> str:
    primary = atom.primary_concept
    if primary is None:
        return f"text:{atom.text}"
    units = tuple(
        sorted({sig.split("@", 1)[1] for sig in atom.value_signatures if "@" in sig})
    )
    return f"{primary}#{','.join(units)}"


def _anchor_overlap(query_terms: frozenset[str], anchor_terms: Sequence[str]) -> tuple[int, tuple[str, ...]]:
    shared = [term for term in anchor_terms if term in query_terms]
    # 去掉纯泛词（anchor_terms 已在抽取时过滤大部分），保留命中明细。
    distinctive = [t for t in shared if t not in GENERIC_ANCHOR_TOKENS]
    return len(distinctive), tuple(sorted(set(distinctive)))


def _query_concepts(query_text: str) -> tuple[tuple[str, str], ...]:
    return detect_concepts(normalize_text(query_text))


class ConditionImpactAnalyzer:
    """条件级差异分析 + 追问命中裁定。

    判定原则：只有当追问实际涉及新旧版本之间发生变化的**入排/排除筛选条件**
    （阈值改变、新增条件、删除条件）时才建议暂缓；仅措辞改写或程序性条款变化
    不阻断旧版问答；与变更无关的问法继续沿用上一已备案版本。
    """

    def __init__(self, generic_stop_terms: Iterable[str] = ()) -> None:
        self.stop_terms = frozenset(GENERIC_ANCHOR_TOKENS) | frozenset(generic_stop_terms)

    def diff_clause_conditions(
        self,
        legacy_clause: ProtocolClause,
        central_clause: ProtocolClause | None,
        change_type_override: str | None = None,
    ) -> tuple[ConditionChange, ...]:
        if central_clause is None:
            # 旧版存在、新版删除的条款：其全部条件视为 REMOVED。
            return tuple(
                ConditionChange(
                    change_type="REMOVED_CONDITION",
                    domain=atom.domain,
                    clause_id=legacy_clause.clause_id,
                    condition_key=_atom_key(atom),
                    concept_ids=atom.concepts,
                    label=self._label_for(atom),
                    old_snippet=atom.text,
                    new_snippet="",
                    old_value=";".join(atom.value_signatures),
                    new_value="",
                    anchor_terms=atom.anchor_terms,
                )
                for atom in split_condition_atoms(legacy_clause.text, legacy_clause.section)
            )

        old_atoms = split_condition_atoms(legacy_clause.text, legacy_clause.section)
        new_atoms = split_condition_atoms(central_clause.text, central_clause.section)
        changes: list[ConditionChange] = []
        used_new: set[int] = set()

        # 1) 概念/单位键精确配对。
        old_by_key: dict[str, list[int]] = {}
        for idx, atom in enumerate(old_atoms):
            old_by_key.setdefault(_atom_key(atom), []).append(idx)
        new_by_key: dict[str, list[int]] = {}
        for idx, atom in enumerate(new_atoms):
            new_by_key.setdefault(_atom_key(atom), []).append(idx)

        paired_old: set[int] = set()
        for key, old_indices in old_by_key.items():
            new_indices = new_by_key.get(key, [])
            for pos, old_idx in enumerate(old_indices):
                if pos >= len(new_indices):
                    break
                new_idx = new_indices[pos]
                used_new.add(new_idx)
                paired_old.add(old_idx)
                self._append_pair_change(
                    changes, legacy_clause, central_clause,
                    old_atoms[old_idx], new_atoms[new_idx],
                    force_type=change_type_override,
                )

        # 2) 剩余原子按锚点 token 重叠做模糊配对（同义改写兜底）；
        #    主指标概念不同的原子禁止跨条件配对，避免把肌酐阈值与 eGFR 阈值错配。
        for old_idx, old_atom in enumerate(old_atoms):
            if old_idx in paired_old:
                continue
            best_new = -1
            best_score = 0
            for new_idx, new_atom in enumerate(new_atoms):
                if new_idx in used_new:
                    continue
                if (
                    old_atom.primary_concept is not None
                    and new_atom.primary_concept is not None
                    and old_atom.primary_concept != new_atom.primary_concept
                ):
                    continue
                old_set = frozenset(old_atom.anchor_terms)
                new_set = frozenset(new_atom.anchor_terms)
                if not old_set or not new_set:
                    continue
                overlap = len(old_set & new_set)
                coefficient = overlap / min(len(old_set), len(new_set))
                score = overlap + coefficient
                if score > best_score:
                    best_score = score
                    best_new = new_idx
            if best_new >= 0 and best_score >= 2.0:
                new_idx = best_new
                used_new.add(new_idx)
                paired_old.add(old_idx)
                self._append_pair_change(
                    changes, legacy_clause, central_clause,
                    old_atoms[old_idx], new_atoms[new_idx],
                    force_type=change_type_override,
                    fuzzy=True,
                )

        # 3) 新版独有原子 = 新增筛选条件（覆盖“旧版漏掉新增排除条件”）。
        for new_idx, atom in enumerate(new_atoms):
            if new_idx in used_new:
                continue
            changes.append(
                ConditionChange(
                    change_type="ADDED_CONDITION",
                    domain=atom.domain,
                    clause_id=central_clause.clause_id,
                    condition_key=_atom_key(atom),
                    concept_ids=atom.concepts,
                    label=self._label_for(atom),
                    old_snippet="",
                    new_snippet=atom.text,
                    old_value="",
                    new_value=";".join(atom.value_signatures),
                    anchor_terms=atom.anchor_terms,
                )
            )

        # 4) 旧版独有原子 = 删除条件。
        for old_idx, atom in enumerate(old_atoms):
            if old_idx in paired_old:
                continue
            changes.append(
                ConditionChange(
                    change_type="REMOVED_CONDITION",
                    domain=atom.domain,
                    clause_id=legacy_clause.clause_id,
                    condition_key=_atom_key(atom),
                    concept_ids=atom.concepts,
                    label=self._label_for(atom),
                    old_snippet=atom.text,
                    new_snippet="",
                    old_value=";".join(atom.value_signatures),
                    new_value="",
                    anchor_terms=atom.anchor_terms,
                )
            )
        return tuple(changes)

    def _append_pair_change(
        self,
        changes: list[ConditionChange],
        legacy_clause: ProtocolClause,
        central_clause: ProtocolClause,
        old_atom: ConditionAtom,
        new_atom: ConditionAtom,
        force_type: str | None = None,
        fuzzy: bool = False,
    ) -> None:
        if old_atom.value_signatures == new_atom.value_signatures:
            # 取值相同但文本语义大幅改写（如脑转移由“有症状排除”翻转为“稳定后允许”），
            # 仍记为 CRITERION_REWORDED 参与追问裁定；高相似的纯措辞/排版变化忽略。
            old_set = frozenset(old_atom.anchor_terms)
            new_set = frozenset(new_atom.anchor_terms)
            if old_set and new_set:
                similarity = len(old_set & new_set) / min(len(old_set), len(new_set))
            else:
                similarity = 1.0
            if similarity >= 0.5:
                return
            domain = (
                "ELIGIBILITY"
                if old_atom.domain == "ELIGIBILITY" or new_atom.domain == "ELIGIBILITY"
                else "OPERATIONAL"
            )
            if domain == "OPERATIONAL":
                return
            change_type = "CRITERION_REWORDED"
        else:
            change_type = force_type or "THRESHOLD_CHANGED"
            if fuzzy and not old_atom.value_signatures and not new_atom.value_signatures:
                change_type = "CRITERION_REWORDED"
        domain = (
            "ELIGIBILITY"
            if old_atom.domain == "ELIGIBILITY" or new_atom.domain == "ELIGIBILITY"
            else "OPERATIONAL"
        )
        changes.append(
            ConditionChange(
                change_type=change_type,
                domain=domain,
                clause_id=central_clause.clause_id,
                condition_key=_atom_key(new_atom),
                concept_ids=tuple(dict.fromkeys(old_atom.concepts + new_atom.concepts)),
                label=self._label_for(new_atom),
                old_snippet=old_atom.text,
                new_snippet=new_atom.text,
                old_value=";".join(old_atom.value_signatures),
                new_value=";".join(new_atom.value_signatures),
                anchor_terms=tuple(
                    dict.fromkeys(old_atom.anchor_terms + new_atom.anchor_terms)
                ),
            )
        )

    @staticmethod
    def _label_for(atom: ConditionAtom) -> str:
        labels = {
            "egfr": "eGFR/肌酐清除率阈值",
            "serum_creatinine": "血清肌酐阈值",
            "total_bilirubin": "总胆红素阈值",
            "alt_ast": "ALT/AST 肝酶阈值",
            "ecog": "ECOG 体能评分",
            "lvef": "LVEF 射血分数阈值",
            "ntprobnp": "NT-proBNP 阈值",
            "potassium": "血钾阈值",
            "age": "年龄上限/范围",
            "brain_metastasis": "脑转移排除/例外条件",
            "ici_checkpoint": "免疫检查点抑制剂洗脱条件",
            "washout": "洗脱窗口",
            "steroid": "激素剂量限制",
            "radiotherapy": "放疗稳定窗口",
            "survival": "预期生存期要求",
            "diagnosis_nsclc": "肿瘤分期/病理确诊",
            "informed_consent": "知情同意",
            "nyha": "NYHA 心功能分级",
            "cardiac_rhythm": "心律要求",
            "ctdna_mrd": "ctDNA-MRD 伴随检测",
            "hepatitis": "活动性肝炎排除",
            "cardiac_history": "心脏病史排除",
            "pharmacy_ops": "药房配药规程",
            "blinding_ops": "盲态/揭盲规程",
            "egfr_formula": "eGFR 估算公式",
        }
        for concept in atom.concepts:
            if concept in labels:
                return labels[concept]
        return atom.text[:24]

    def analyze(
        self,
        protocol_id: str,
        legacy_amendment: ProtocolAmendment,
        central_amendment: ProtocolAmendment,
        query_text: str,
    ) -> ChangeImpactReport:
        legacy_map = {clause.clause_id: clause for clause in legacy_amendment.clauses}
        central_map = {clause.clause_id: clause for clause in central_amendment.clauses}
        legacy_ids = set(legacy_map)
        central_ids = set(central_map)
        changed_shared = {
            cid
            for cid in legacy_ids & central_ids
            if legacy_map[cid].text_sha256 != central_map[cid].text_sha256
        }
        changed_clause_ids = tuple(
            sorted(changed_shared | (central_ids - legacy_ids) | (legacy_ids - central_ids))
        )

        all_changes: list[ConditionChange] = []
        for cid in sorted(legacy_ids | central_ids):
            old_clause = legacy_map.get(cid)
            new_clause = central_map.get(cid)
            if old_clause is not None and new_clause is not None:
                if old_clause.text_sha256 == new_clause.text_sha256:
                    continue
                all_changes.extend(self.diff_clause_conditions(old_clause, new_clause))
            elif new_clause is not None:
                # 新增条款：以新版条款自身原子作为 ADDED_CONDITION
                # （覆盖“旧版漏掉新增排除条件”的核心场景）。
                for atom in split_condition_atoms(new_clause.text, new_clause.section):
                    all_changes.append(
                        ConditionChange(
                            change_type="ADDED_CONDITION",
                            domain=atom.domain,
                            clause_id=new_clause.clause_id,
                            condition_key=_atom_key(atom),
                            concept_ids=atom.concepts,
                            label=self._label_for(atom),
                            old_snippet="",
                            new_snippet=atom.text,
                            old_value="",
                            new_value=";".join(atom.value_signatures),
                            anchor_terms=atom.anchor_terms,
                        )
                    )
            elif old_clause is not None:
                all_changes.extend(self.diff_clause_conditions(old_clause, None))

        query_norm = normalize_text(query_text)
        query_token_set = frozenset(span.normalized_token for span in tokenize_with_offsets(query_text))
        query_concepts = set(concept for concept, _ in _query_concepts(query_text))
        query_units = {
            span.normalized_token
            for span in tokenize_with_offsets(query_text)
            if span.kind == "medical_unit"
        }
        query_has_number = any(
            re.fullmatch(r"\d+(?:\.\d+)?", tok) for tok in query_token_set
        )

        touched_keys: list[str] = []
        touched_clauses: list[str] = []
        matched_terms: list[str] = []
        for change in all_changes:
            if change.domain != "ELIGIBILITY":
                continue
            touched = False
            reason_terms: tuple[str, ...] = ()

            # 规则 A：追问命中变更条件的归一概念（高精度主信号）。
            concept_hit = sorted(query_concepts & set(change.concept_ids))
            if concept_hit:
                touched = True
                reason_terms = tuple(concept_hit)

            # 规则 B：追问与变更条件的区分性锚点 token 共享。
            if not touched:
                overlap_count, shared = _anchor_overlap(query_token_set, change.anchor_terms)
                if shared:
                    latin_shared = [t for t in shared if re.search(r"[a-z0-9]", t)]
                    cjk_shared = [t for t in shared if not re.search(r"[a-z0-9]", t)]
                    # 至少一个拉丁/数值医学锚点，或两个以上中文区分锚点，避免单个泛双字误命中。
                    if latin_shared or len(cjk_shared) >= 2:
                        touched = True
                        reason_terms = shared

            # 规则 C：追问给出同单位数值诉求（如“eGFR 低于 55”）且变更含同单位阈值。
            if not touched and query_has_number and query_units:
                change_units = {
                    sig.split("@", 1)[1]
                    for sig in (change.old_value.split(";") + change.new_value.split(";"))
                    if "@" in sig
                }
                if query_units & change_units:
                    touched = True
                    reason_terms = tuple(sorted(query_units & change_units))

            if touched:
                if change.condition_key not in touched_keys:
                    touched_keys.append(change.condition_key)
                if change.clause_id not in touched_clauses:
                    touched_clauses.append(change.clause_id)
                for term in reason_terms:
                    if term not in matched_terms:
                        matched_terms.append(term)

        eligibility_changes = [c for c in all_changes if c.domain == "ELIGIBILITY"]
        return ChangeImpactReport(
            protocol_id=protocol_id,
            legacy_amendment_id=legacy_amendment.amendment_id,
            central_amendment_id=central_amendment.amendment_id,
            changed_clause_ids=changed_clause_ids,
            condition_changes=tuple(all_changes),
            touched_condition_keys=tuple(touched_keys),
            touched_clause_ids=tuple(touched_clauses),
            matched_query_terms=tuple(matched_terms),
            query_touches_change=bool(touched_keys),
            eligibility_change_count=len(eligibility_changes),
        )
