"""HTTP 集成测试的有界状态轮询。"""

import time


def wait_for_task(client, task_id, headers=None):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        response = client.get(f"/v1/tasks/{task_id}", headers=headers)
        assert response.status_code == 200
        task = response.json()
        if task["status"] in {"succeeded", "failed", "cancelled"}:
            return task
        time.sleep(0.01)
    raise AssertionError("任务没有在期限内结束")
