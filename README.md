# 跨论文证据对照 · V3

在包根目录运行合成演练、零摩擦 `run-auto` 与完整自检：

```bash
python3 -B examples/run_minimal_demo.py
python3 -B examples/run_minimal_demo.py --stdlib-only
python3 -B scripts/self_check.py --strict-github
```

Python 3.9+，标准库即可，无安装步骤。默认如有 SciPy 则独立计算四分位距并在轨迹记录偏差。PDF 先尝试可确定复算的内置文字层解析，遇到不完整字体映射再依次调用环境中的 PyMuPDF、pdftotext、pypdf、pdfminer、pdfplumber；`--stdlib-only` 关闭这些外部调用。相同段落和计划应得到相同核心哈希。无 OCR。

## 零摩擦一步主路径（`run-auto`）

每个案例使用独立的输入、工作和输出目录。输入目录可包含 `case.json`、`task.md`、`comparison-workorder.json` 及论文语料；即使缺少工单或研究语料放在 `materials_dir`（含向上两级路径自动探测并隔离 `.git`/`work`/`output`/`_index`/`test_*` 夹具），`run-auto` 也会自动完成盘点、逐字锚点抽取、精确单位换算（缺分子量保留原单位 `unconvertible_missing_mw`）、六维不可比拦截、冲突归因、`claims`/`draft.md` 生成与封闭契约编译：

```bash
S="${SKILL_DIR:-/skills/weekly-skill}"
[ -d "$S" ] || S="/skills/cross-paper-evidence-comparison"
I="/input"
W="/app/work"
O="/app/output"
python3 -B "$S/scripts/skill_runner.py" run-auto --input "$I" --work "$W" --output "$O"
python3 -B "$S/scripts/skill_runner.py" status --work "$W"
```

如需分步审阅与人工覆写，可使用分页上限 `<= 2800` 字符的 `inspect` 查看语料，并用 `--resume-from` 与 `--review-overlay` 重入：

```bash
python3 -B "$S/scripts/skill_runner.py" inspect --work "$W" --list --max-chars 2800
python3 -B "$S/scripts/skill_runner.py" run-auto --input "$I" --work "$W" --output "$O" --resume-from verify --review-overlay "$W/review.json"
```

支持 PDF、JATS/Europe PMC XML、HTML、MD、TXT、JSON/JSONL、CSV/TSV、SQLite、XLSX、BibTeX（`.bib`）、RIS（`.ris`）、PubMed（`.nbib`）与 LaTeX（`.tex`，自动隔离参考文献区）。仅单篇可读文献时强制输出 `partial` 且不生成跨篇可比子集。

## 输出与 `<= 72,000 B` 保真压缩

|文件|用途|
|---|---|
|result.json|按案例契约投影的结果（`<= 72,000 B`；超限先落盘 `_index/result_full.json` 再显着性保真压缩，非空数组不清零）|
|comparison_report.md|七节对照报告和声明链|
|common_field_matrix.csv|原始单元格、归一值及坐标|
|comparability_and_conflict_matrix.csv|逐对六维状态与冲突证据|
|tool_trace.json|脱敏命令和输入输出指纹|
|final_reply_brief.md|完整句简报|
|comparison_snapshot.json|审阅后输入、规则参数和计算摘要|
|repro_comparison_audit.py|独立重算快照中的比较并核对哈希|

支持本地 `$ref`、`allOf`/`oneOf`/`anyOf`、`additionalProperties: false`、`unevaluatedProperties: false` 与封闭 `output_contract`。门禁异常退出码为 `2`，检查 `$W/gate_report.json` 修正被拒输入后重跑依赖步骤。

MIT 许可。通用解析函数改编自同系列 MIT 许可工具，保留原版权声明。
