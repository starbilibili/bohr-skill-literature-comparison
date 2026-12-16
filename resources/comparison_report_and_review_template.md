# 对照报告复核表

1. 问题与纳入范围是否符合工单？
2. 每个研究臂能否定位到段落或表格？
3. 换算标度与原始值能否复算？
4. 每个子集是否对全部配对执行六项检查？
5. 条件差异是否有双端引句？能否排除其他解释？
6. 各个工单回答是否引用有效声明编号？
7. 缺失信息、不可比条件与人工复核动作是否齐全？

在工作目录建立 review.json。示例为 `{"reviews":[{"arm_id":"arm-a","decision":"agree"}]}`。换锚时将 decision 改为 replace，并提供 replace 对象，填入 paragraph_id、evidence_anchor、evidence_quote。只允许在同一篇论文内重选有依据的段落。运行综合步骤加 `--review-overlay "$W/review.json"` 后重新对账和编译。agreement_rate 反映复算，adjudication_agreement_rate 为抽检中同意条数占比。

简报保留状态、产物、关键缺口与已核对的子集结果。整句选取，最多 2500 字符且估算不超过 400 tokens。输出完整报告前先用 claim_id 定位引句和复算行。
