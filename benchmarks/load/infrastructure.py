"""Record what the deployment did while a load phase ran.

A throwaway tenant isolates data, not capacity: the run shares the service's
tasks and the database cluster with everything else on that environment. For a
scaling scenario the result therefore needs the capacity side as well, taken
from the same clock as the load:

- ECS service desired, running, pending and load-balancer-healthy task counts,
  sampled while k6 runs.
- ECS service events and Application Auto Scaling activities inside the window.
- CloudWatch CPU and memory for the service, and connections, database load and
  CPU for the Aurora cluster.

Everything here is a read-only describe or get call. It is off unless
``--ecs-service`` or ``--aurora-cluster`` is passed, and a failed call is
recorded in the result instead of failing the run.
"""

from datetime import datetime, timedelta, timezone
import threading
from typing import Any

SAMPLE_SECONDS = 15
CLOUDWATCH_PERIOD_SECONDS = 60
ECS_METRICS = ("CPUUtilization", "MemoryUtilization")
AURORA_METRICS = ("DatabaseConnections", "DBLoad", "CPUUtilization")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class InfrastructureWatch:
    """Context manager around the load phase; ``report()`` afterwards returns the record."""

    def __init__(self, *, ecs_service: str | None, aurora_cluster: str | None, region: str | None) -> None:
        self._cluster, _, self._service = (ecs_service or "").partition("/")
        if ecs_service and not self._service:
            raise SystemExit("--ecs-service takes <cluster>/<service>")
        self._aurora_cluster = aurora_cluster
        self._region = region
        self._samples: list[dict[str, Any]] = []
        self._errors: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at: datetime | None = None
        self._finished_at: datetime | None = None
        self._session: Any = None

    @property
    def enabled(self) -> bool:
        return bool(self._service or self._aurora_cluster)

    def _client(self, name: str) -> Any:
        if self._session is None:
            import boto3.session

            self._session = boto3.session.Session(region_name=self._region)
        return self._session.client(name)

    def _describe_service(self) -> dict[str, Any]:
        return self._client("ecs").describe_services(cluster=self._cluster, services=[self._service])["services"][0]

    def _sample(self) -> None:
        try:
            service = self._describe_service()
            sample = {
                "at": _iso(datetime.now(timezone.utc)),
                "desired": service["desiredCount"],
                "running": service["runningCount"],
                "pending": service["pendingCount"],
            }
            target_groups = [
                balancer["targetGroupArn"]
                for balancer in service.get("loadBalancers", [])
                if "targetGroupArn" in balancer
            ]
            if target_groups:
                elb = self._client("elbv2")
                sample["healthy"] = sum(
                    target["TargetHealth"]["State"] == "healthy"
                    for arn in target_groups
                    for target in elb.describe_target_health(TargetGroupArn=arn)["TargetHealthDescriptions"]
                )
            self._samples.append(sample)
        except Exception as error:  # noqa: BLE001 - observation must never fail the load run
            self._errors.append(f"ECS sample: {error}")

    def _sample_until_stopped(self) -> None:
        while True:
            self._sample()
            if self._stop.wait(SAMPLE_SECONDS):
                self._sample()
                return

    def __enter__(self) -> "InfrastructureWatch":
        self._started_at = datetime.now(timezone.utc)
        if self._service:
            self._thread = threading.Thread(target=self._sample_until_stopped, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._finished_at = datetime.now(timezone.utc)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=60)

    def _metric_series(self, namespace: str, metrics: tuple[str, ...], dimensions: list[dict[str, str]]) -> dict:
        assert self._started_at is not None and self._finished_at is not None
        queries = [
            {
                "Id": f"m{index}{statistic.lower()}",
                "Label": f"{metric}.{statistic.lower()}",
                "MetricStat": {
                    "Metric": {"Namespace": namespace, "MetricName": metric, "Dimensions": dimensions},
                    "Period": CLOUDWATCH_PERIOD_SECONDS,
                    "Stat": statistic,
                },
            }
            for index, metric in enumerate(metrics)
            for statistic in ("Average", "Maximum")
        ]
        response = self._client("cloudwatch").get_metric_data(
            MetricDataQueries=queries,
            StartTime=self._started_at - timedelta(seconds=CLOUDWATCH_PERIOD_SECONDS),
            EndTime=self._finished_at + timedelta(seconds=CLOUDWATCH_PERIOD_SECONDS),
            ScanBy="TimestampAscending",
        )
        return {
            series["Label"]: [
                {"at": _iso(at), "value": round(value, 3)}
                for at, value in zip(series["Timestamps"], series["Values"], strict=True)
            ]
            for series in response["MetricDataResults"]
        }

    def _in_window(self, moment: datetime) -> bool:
        assert self._started_at is not None and self._finished_at is not None
        return self._started_at <= moment <= self._finished_at + timedelta(seconds=CLOUDWATCH_PERIOD_SECONDS)

    def _collect(self, label: str, record: dict[str, Any], key: str, fetch: Any) -> None:
        try:
            record[key] = fetch()
        except Exception as error:  # noqa: BLE001 - observation must never fail the load run
            self._errors.append(f"{label}: {error}")

    def report(self) -> dict[str, Any] | None:
        if not self.enabled or self._started_at is None or self._finished_at is None:
            return None
        record: dict[str, Any] = {"window": {"from": _iso(self._started_at), "to": _iso(self._finished_at)}}
        if self._service:
            ecs: dict[str, Any] = {"cluster": self._cluster, "service": self._service, "task_counts": self._samples}
            self._collect(
                "ECS service events",
                ecs,
                "service_events",
                lambda: [
                    {"at": _iso(event["createdAt"]), "message": event["message"]}
                    for event in reversed(self._describe_service()["events"])
                    if self._in_window(event["createdAt"])
                ],
            )
            self._collect(
                "Auto Scaling activities",
                ecs,
                "scaling_activities",
                lambda: [
                    {
                        "at": _iso(activity["StartTime"]),
                        "status": activity["StatusCode"],
                        "description": activity["Description"],
                        "cause": activity["Cause"],
                    }
                    for activity in self._client("application-autoscaling").describe_scaling_activities(
                        ServiceNamespace="ecs", ResourceId=f"service/{self._cluster}/{self._service}"
                    )["ScalingActivities"]
                    if self._in_window(activity["StartTime"])
                ],
            )
            self._collect(
                "ECS CloudWatch metrics",
                ecs,
                "metrics",
                lambda: self._metric_series(
                    "AWS/ECS",
                    ECS_METRICS,
                    [{"Name": "ClusterName", "Value": self._cluster}, {"Name": "ServiceName", "Value": self._service}],
                ),
            )
            record["ecs"] = ecs
        if aurora_cluster := self._aurora_cluster:
            aurora: dict[str, Any] = {"cluster": aurora_cluster}
            self._collect(
                "Aurora CloudWatch metrics",
                aurora,
                "metrics",
                lambda: self._metric_series(
                    "AWS/RDS", AURORA_METRICS, [{"Name": "DBClusterIdentifier", "Value": aurora_cluster}]
                ),
            )
            record["aurora"] = aurora
        if self._errors:
            record["errors"] = self._errors
        return record
