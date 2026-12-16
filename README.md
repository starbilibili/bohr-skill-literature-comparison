# 跨论文证据对照 · 1.0

在包根目录运行合成演练与完整自检。

```bash
python3 -B examples/run_minimal_demo.py
python3 -B examples/run_minimal_demo.py --stdlib-only
python3 -B scripts/self_check.py --strict-github
```

Python 3.9+，标准库即可，无安装步骤。默认如有 SciPy 则独立计算四分位距并在轨迹记录偏差。PDF 先尝试可确定复算的内置文字层解析，遇到不完整字体映射再依次调用环境中的 PyMuPDF、pdftotext、pypdf、pdfminer、pdfplumber。可选工具只使用现有安装，--stdlib-only 关闭这些调用。相同段落和计划应得到相同核心哈希。复杂 PDF 可能只有外部工具能读，切换提取器后须重新检查锚点。无 OCR。

## 用自己的五至十篇论文

每个案例使用独立的输入、工作和输出目录。输入中放 case.json、task.md、comparison-workorder.json 和语料。工单格式见 examples/minimal_case。对每篇论文提供 documents 数组项，填 path 和 source_document_id。优先使用结构内 ID。不提供路径映射时，文件主名作为后备。相同研究的不同发表版本由阅读者识别并记录，字节重复项由盘点标记。

按 SKILL.md 依次运行以下步骤。在工作目录分批写入计划、回答和草稿。最小完整字段示例在 examples/minimal_case_replay.json，正式任务应只从实际材料取值。命令使用 Bash。

```bash
S="$PWD"
I=/input
W=/app/work
O=/app/output
stage() { python3 -B "$S/scripts/$1.py" --work "$W" "${@:2}"; }
stage corpus_and_workorder_inventory --input "$I" --output "$O"
stage inspect_comparison_corpus --list
stage inspect_comparison_corpus --workorder
# 准备 comparison_plan.json
stage common_field_and_trace_verifier
stage unit_and_value_recalculator
stage comparability_and_synthesis_engine
stage comparability_and_synthesis_engine --rollback-verify
# 准备 comparison_payload.json 和 draft.md
stage comparison_reconciler
stage contract_compiler --append-missing-claims
stage consistency_auditor
python3 -B "$O/repro_comparison_audit.py"
```

任一步可加 --stdlib-only。诊断命令 stage tool_runner sha256 task.md 只读已登记文件。清单支持 PDF、JATS/Europe PMC XML、HTML、MD、TXT、JSON/JSONL、CSV/TSV、SQLite、XLSX、BibTeX、RIS。参考条目仅作线索。文本层无法辨认、材料损坏或缺篇须保留缺口。无可验证的研究臂时使用盘点产生的早期 partial，列出缺失材料。

## 输出和复核

|文件|用途|
|---|---|
|result.json|按案例契约投影的结果|
|comparison_report.md|七节对照报告和声明链|
|common_field_matrix.csv|原始单元格、归一值及坐标|
|comparability_and_conflict_matrix.csv|逐对六维状态与冲突证据|
|tool_trace.json|脱敏命令和输入输出指纹|
|final_reply_brief.md|完整句简报|
|comparison_snapshot.json|审阅后输入、规则参数和计算摘要|
|repro_comparison_audit.py|独立重算快照中的比较并核对哈希|

重放轨迹需设置 S、I、W、O，保留原始输入与 Agent 在工作目录编写的文件。只重放自己核对过的命令。独立重算仅需末两份文件。原始语料与引句的归属校验在完整流程中执行。契约禁止附加字段时查工作目录 candidate.json。投影文件为字段到模板的 JSON 映射。支持本地引用、组合分支、常用类型、枚举、范围与递归封闭对象，其他约束请按 advisory 人工检查。门禁异常退出码为 2，检查 gate_report.json，先修被拒的输入再重跑依赖步骤。

## 维护

config 的 YAML 采用 JSON 子集，收录本项目的别名和容差示例。schemas 给出输入契约，resources 说明抽取、冲突解释和复核。新增别名时核对化学形态与数据集版本，修改后重跑示例并复核可比配对变化。新论文需重新盘点和计算，已有证据行可按内容哈希核对后复用。命中原句无法单独证明语义归属，尤其需抽查表头、否定和分母。人工复核仍是交付的一部分。

MIT 许可。通用解析函数改编自同系列 MIT 许可工具，保留原版权声明。
