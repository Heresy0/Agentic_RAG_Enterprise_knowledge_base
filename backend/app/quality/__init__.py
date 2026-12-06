# 质量流程从 capture.py 收集单次问答证据，经 service.py 保存快照和反馈，再由 reviews.py 审核并形成样本版本。
# 评测 Worker 按指定样本和预算运行，verification.py 比较基线与候选结果并处理改进记录。

"""Private QA observations and explicitly shared user feedback."""
