# 从 service.py 进入制造问答。它通过 access.py 读取工单，再由 applicability.py 选版。
# answer_context.py 将核验过的工单字段交给共享问答服务，scope.py 保存检索时的文档版本约束。
"""Manufacturing contracts and, in later phases, trusted work-order orchestration."""
