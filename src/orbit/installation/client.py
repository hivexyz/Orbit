"""接入组件到 Orbit 服务的 HTTP 客户端；不开放入站端口，只主动轮询与上报。"""

from typing import Any

import httpx


class ClientError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


class OrbitClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        installation_id: str,
        *,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.installation_id = installation_id
        self.timeout = timeout
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def _request(
        self, method: str, path: str, *, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = self._client.request(method, path, json=json_body)
        if response.status_code >= 400:
            detail = response.text[:2000]
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    detail = str(payload.get("detail") or payload.get("code") or detail)
            except ValueError:
                pass
            raise ClientError(response.status_code, detail)
        data = response.json()
        if not isinstance(data, dict):
            raise ClientError(response.status_code, "服务返回格式无效")
        return data

    def probe_nonce(self) -> dict[str, Any]:
        return self._request("GET", f"/v1/installations/{self.installation_id}/probe")

    def probe(self, report: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/v1/installations/{self.installation_id}/probe", json_body=report
        )

    def create_run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/v1/installations/{self.installation_id}/runs", json_body=payload
        )

    def upload_events(self, run_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/runs/{run_id}/events",
            json_body={"events": events},
        )

    def upload_receipt(self, run_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/runs/{run_id}/receipt",
            json_body=receipt,
        )

    def sync(self, active_run_ids: list[str]) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/sync",
            json_body={"active_run_ids": active_run_ids},
        )

    def claim_execution(self) -> dict[str, Any]:
        return self._request("POST", f"/v1/installations/{self.installation_id}/executions/claim")

    def report_execution_progress(
        self, job_id: str, lease_id: str, event: dict[str, Any]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/executions/{job_id}/progress",
            json_body={"lease_id": lease_id, "event": event},
        )

    def heartbeat_execution(self, job_id: str, lease_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/executions/{job_id}/heartbeat",
            json_body={"lease_id": lease_id},
        )

    def complete_execution(
        self,
        job_id: str,
        lease_id: str,
        artifact: dict[str, Any],
        engine_session_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/executions/{job_id}/complete",
            json_body={
                "lease_id": lease_id,
                "artifact": artifact,
                "engine_session_id": engine_session_id,
            },
        )

    def download_package(self, job_id: str) -> dict[str, Any]:
        return self._request(
            "GET", f"/v1/installations/{self.installation_id}/deliveries/{job_id}/package"
        )

    def ack_delivery(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/deliveries/{job_id}/ack",
            json_body=payload,
        )

    def ack_revocation(self, binding_id: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/bindings/{binding_id}/revoke-ack",
        )

    def import_skill(self, files: list[dict[str, Any]], source: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/v1/installations/{self.installation_id}/import-skill",
            json_body={"files": files, "source": source},
        )
