# 共同字段和可比性

把工单对象、数据、方法、条件、指标、结论和局限映射到 common_field_schema。使用稳定字段名，附定义、允许单位和判定边界。原文标签放在研究臂中，其余字段以 fields 存原句片段。空字段同时写入 unreported_fields，缺失预算子键也要列出。分母、数据版本、训练划分、评价集或基线有差异时拆臂。在不同论文中保持预算键名一致。

四元组由 source_document_id、paragraph_id、evidence_anchor 和 evidence_quote 构成。按原文引用，表格须覆盖列名和数据行。主引句之外的依据写在 field_evidence，例如键 budget.dose 对应剂量的四元组。为防止用同一段的其他数字替代，尽量只取所需行及其表头。核对小数比例和百分数的量纲。分子量使用 g/mol，只有给出原文依据才填 molecular_weight。温差填 delta=true。转换目标可用 target_unit 指定。

比较任务、指标、换算单位、对象、目标物和预算。连续量采用两值差的绝对值除以较大绝对值，默认容差 0.20，两个零视为一致。pH 使用绝对差 1，温度使用绝对差 5 K。工单 budget_fields 指定必要键，budget_tolerance 覆盖 relative、pH_abs_tol、temp_abs_tol_K 或指定键的相对容差。额外限制由阅读者明确写入字段和评述。别名只接受确认等义的名称。
