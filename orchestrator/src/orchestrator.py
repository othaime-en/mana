"""
Self-healing orchestrator for CI/CD pipeline
Monitors deployments and automatically handles failures with intelligent recovery
"""

import logging
import time
import requests
import asyncio
from typing import Any, Dict, List, Optional
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
import redis
import json
from kubernetes import client, config as k8s_config
from kubernetes.client.rest import ApiException

from src import metrics
from src.utils import get_audit_logger, AuditAction, split_image_reference, with_tag
from src.alerts import Alert, Alerter, GitHubStatusChannel, SlackChannel, JOB_NOTIFY
from src.config import get_config
from src.diagnosis import Diagnosis, diagnose
from src.guards import Guards
from src.jobs import Job, JobDeferred, JobQueue, PermanentJobError
from src.locks import AppLocks
from src.policy import Action, Decision, Policy, PolicySource, Reason, decide
from src.prometheus import PrometheusClient
from src.verification import evaluate_checks, failed_checks, update_streaks


logger = logging.getLogger(__name__)

audit_logger = get_audit_logger()


class DeploymentStatus(Enum):
    """Deployment status enum"""
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCESS = "success"
    FAILED = "failed"
    ROLLING_BACK = "rolling_back"
    ROLLED_BACK = "rolled_back"
    RETRY_SCHEDULED = "retry_scheduled"
    VERIFYING = "verifying"


class FailureType(Enum):
    """Types of failures"""
    BUILD_FAILURE = "build_failure"
    TEST_FAILURE = "test_failure"
    DEPLOYMENT_FAILURE = "deployment_failure"
    HEALTH_CHECK_FAILURE = "health_check_failure"
    SMOKE_TEST_FAILURE = "smoke_test_failure"
    TIMEOUT = "timeout"
    ROLLOUT_STUCK = "rollout_stuck"
    VERIFICATION_FAILURE = "verification_failure"


NON_ROLLBACK_FAILURES = frozenset({
    FailureType.BUILD_FAILURE,
    FailureType.TEST_FAILURE,
})

ACTIVE_STATUSES = frozenset({
    DeploymentStatus.IN_PROGRESS,
    DeploymentStatus.RETRY_SCHEDULED,
    DeploymentStatus.ROLLING_BACK,
    DeploymentStatus.VERIFYING,
})

TERMINAL_STATUSES = frozenset({
    DeploymentStatus.SUCCESS,
    DeploymentStatus.FAILED,
    DeploymentStatus.ROLLED_BACK,
})

STATE_TTL_SECONDS = 86400
ACTIVE_INDEX_KEY = "mana:active"
RECENT_INDEX_KEY = "mana:recent"
RECENT_INDEX_LIMIT = 1000
RECENT_PAGE_SIZE = 50

JOB_RETRY_RERUN = "retry_rerun"
JOB_ROLLBACK = "rollback"
JOB_VERIFY = "verify"
LOCK_RETRY_SECONDS = 5.0
GITHUB_RETRYABLE_CODES = frozenset({403, 409, 429})


class ContainerNotFoundError(Exception):
    """The Deployment has no container Mana can identify as the application"""


REVISION_ANNOTATION = "deployment.kubernetes.io/revision"


class RollbackError(Exception):
    """A rollback patch was accepted but did not produce the expected image"""


class GitHubRetryableError(Exception):
    """GitHub did not accept the re-run now, but may accept it later"""


def rollout_complete(deployment, generation: int) -> bool:
    """
    Whether the Deployment finished rolling out the given generation

    Mirrors kubectl rollout status: the controller has observed the spec, all
    replicas are updated, and no replicas from older revisions remain.
    """
    status = deployment.status
    updated = status.updated_replicas or 0
    return (
        (status.observed_generation or 0) >= generation
        and updated == deployment.spec.replicas
        and (status.replicas or 0) == updated
    )


def find_container(deployment, deployment_name: str):
    """
    Return the application container of a Deployment

    Matches the container named like the Deployment, or the only container
    when there is exactly one.
    """
    containers = deployment.spec.template.spec.containers or []
    for container in containers:
        if container.name == deployment_name:
            return container
    if len(containers) == 1:
        return containers[0]
    names = [container.name for container in containers]
    raise ContainerNotFoundError(
        f"No container named {deployment_name} in deployment (found {names})"
    )


@dataclass
class DeploymentState:
    """Deployment state tracking"""
    deployment_id: str
    namespace: str
    app_name: str
    version: str
    status: DeploymentStatus
    previous_version: Optional[str]
    retry_count: int
    failure_type: Optional[FailureType]
    timestamp: float
    metadata: Dict
    started_at: Optional[float] = None
    first_failure_at: Optional[float] = None
    finished_at: Optional[float] = None
    diagnosis: Optional[str] = None
    attempts: Dict[str, int] = field(default_factory=dict)
    verification: Optional[Dict] = None


@dataclass
class StateTransition:
    """A saved state together with the status it replaced (None if new)"""
    state: DeploymentState
    previous_status: Optional[DeploymentStatus]


class SelfHealingOrchestrator:
    """
    Self-healing orchestrator for CI/CD pipeline
    Monitors deployments and automatically handles failures
    """
    
    def __init__(self, use_config: bool = True):
        """
        Initialize orchestrator with validation
        
        Args:
            use_config: If True, loads configuration from config.py (recommended).
                       If False, uses default values for testing.
        """
        if use_config:
            cfg = get_config()
            cfg.validate()  # Validate configuration
            
            # Redis configuration
            self.redis_client = metrics.CountingRedis(
                redis.Redis(**cfg.redis_client_kwargs())
            )
            
            # Validate Redis connection
            try:
                self.redis_client.ping()
                logger.info("Redis connection established")
            except redis.ConnectionError as e:
                logger.critical(f"Cannot connect to Redis: {e}")
                raise RuntimeError("Redis connection failed - orchestrator cannot start") from e
            
            # Retry/Rollback configuration
            self.max_retries = cfg.max_retries
            
            # Exponential backoff configuration
            self.initial_backoff = cfg.initial_backoff
            self.max_backoff = cfg.max_backoff
            self.backoff_multiplier = cfg.backoff_multiplier
            
            # Health check configuration
            self.health_check_timeout = cfg.health_check_timeout
            self.health_check_port = cfg.health_check_port
            self.health_check_path = cfg.health_check_path
            self.max_app_health_failures = 3  # Allow 3 consecutive app health failures
            self.health_poll_seconds = cfg.health_poll_seconds
            self._policy_source = PolicySource(
                cfg.policy_file, cfg.policy_reload_seconds, self._count_policy_reload
            )
            self.prometheus = (
                PrometheusClient(cfg.prometheus_url, cfg.prometheus_timeout_seconds)
                if cfg.prometheus_url else None
            )
            self.lock_ttl = cfg.job_lease_seconds
            slack_webhook_url = cfg.slack_webhook_url
            alert_github_status = cfg.alert_github_status
            
        else:
            # Fallback for testing or manual initialization
            self.redis_client = metrics.CountingRedis(redis.Redis(
                host='localhost',
                port=6379,
                decode_responses=True
            ))
            self.max_retries = 3
            self.initial_backoff = 10.0
            self.max_backoff = 300.0
            self.backoff_multiplier = 2.0
            self.health_check_timeout = 5
            self.health_check_port = 5000
            self.health_check_path = '/health'
            self.max_app_health_failures = 3
            self.health_poll_seconds = 5.0
            self._policy_source = PolicySource(on_reload=self._count_policy_reload)
            self.prometheus = None
            self.lock_ttl = 60.0
            slack_webhook_url = None
            alert_github_status = False
        
        self.jobs = JobQueue(self.redis_client)
        self.locks = AppLocks(self.redis_client, ttl=self.lock_ttl)
        
        # GitHub integration for retry mechanism
        import os
        self.github_token = os.getenv('GITHUB_TOKEN')
        self.github_repo = os.getenv('GITHUB_REPO')  # Format: "owner/repo"
        
        if not self.github_token:
            logger.warning(
                "GITHUB_TOKEN not set - retry functionality will be limited. "
                "Set GITHUB_TOKEN environment variable to enable automatic retries."
            )
        if not self.github_repo:
            logger.warning(
                "GITHUB_REPO not set - retry functionality will be limited. "
                "Set GITHUB_REPO environment variable (format: 'owner/repo')."
            )
        
        channels = []
        if slack_webhook_url:
            channels.append(SlackChannel(slack_webhook_url))
        if alert_github_status and self.github_token and self.github_repo:
            channels.append(GitHubStatusChannel(self.github_token, self.github_repo))
        self.alerter = Alerter(self.jobs, channels)
        logger.info(f"Alert channels: {self.alerter.channel_names or 'none'}")
        
        # Load Kubernetes config
        try:
            k8s_config.load_incluster_config()
            logger.info("Loaded in-cluster Kubernetes config")
        except:
            try:
                k8s_config.load_kube_config()
                logger.info("Loaded local kubeconfig")
            except Exception as e:
                logger.critical(f"Cannot load Kubernetes config: {e}")
                raise RuntimeError("Kubernetes config failed - orchestrator cannot start") from e
        
        self.k8s_apps = client.AppsV1Api()
        self.k8s_core = client.CoreV1Api()
        self.k8s_version = client.VersionApi()
        
        logger.info(
            "Self-Healing Orchestrator initialized successfully",
            extra={
                "max_retries": self.max_retries,
                "initial_backoff": self.initial_backoff,
                "max_backoff": self.max_backoff,
                "github_integration": bool(self.github_token and self.github_repo)
            }
        )
    
    @staticmethod
    def _count_policy_reload(outcome: str) -> None:
        metrics.policy_reloads_total.labels(outcome=outcome).inc()
    
    @property
    def policy(self) -> Policy:
        """The recovery policy in force; picks up a changed policy file"""
        return self._policy_source.policy
    
    @policy.setter
    def policy(self, value: Policy) -> None:
        self._policy_source = PolicySource(policy=value)
    
    def policy_info(self) -> Dict:
        """Where the policy comes from and when it was last loaded"""
        source = self._policy_source
        return {
            'file': source.path or None,
            'reload_seconds': source.reload_seconds,
            'loaded_at': source.loaded_at,
            'verification_active': (
                self.prometheus is not None and self.policy.verification.enabled
            )
        }
    
    @property
    def guards(self) -> Guards:
        """Deny-list and circuit breaker over the current Redis client"""
        return Guards(self.redis_client)
    
    def calculate_backoff(self, retry_count: int) -> float:
        """
        Calculate exponential backoff delay
        
        Args:
            retry_count: Current retry attempt number (1-indexed)
            
        Returns:
            Backoff delay in seconds
        """
        backoff = self.initial_backoff * (self.backoff_multiplier ** (retry_count - 1))
        return min(backoff, self.max_backoff)
    
    def check_application_health(
        self,
        namespace: str,
        deployment_name: str,
        port: Optional[int] = None,
        health_path: Optional[str] = None
    ) -> bool:
        """
        Check application health by calling its health endpoint
        
        Args:
            namespace: Kubernetes namespace
            deployment_name: Name of deployment
            port: Application port (uses config if not specified)
            health_path: Health check endpoint path (uses config if not specified)
            
        Returns:
            True if at least one pod is healthy, False otherwise
        """
        # Use configured values if not provided
        port = port or self.health_check_port
        health_path = health_path or self.health_check_path
        
        try:
            # Get pods for deployment
            pods = self.k8s_core.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"app={deployment_name}"
            )
            
            if not pods.items:
                logger.warning(f"No pods found for deployment {deployment_name}")
                return False
            
            # Check health of each pod
            healthy_pods = 0
            total_running_pods = 0
            
            for pod in pods.items:
                if pod.status.phase != "Running":
                    continue
                
                total_running_pods += 1
                pod_ip = pod.status.pod_ip
                if not pod_ip:
                    continue
                
                try:
                    # Call health endpoint
                    health_url = f"http://{pod_ip}:{port}{health_path}"
                    response = requests.get(
                        health_url,
                        timeout=self.health_check_timeout
                    )
                    
                    if response.status_code == 200:
                        # Verify response has expected structure
                        try:
                            data = response.json()
                            if data.get('status') == 'healthy':
                                healthy_pods += 1
                                logger.debug(
                                    f"Pod {pod.metadata.name} health check passed"
                                )
                            else:
                                logger.warning(
                                    f"Pod {pod.metadata.name} returned unhealthy status: {data}"
                                )
                        except json.JSONDecodeError:
                            logger.warning(
                                f"Pod {pod.metadata.name} health endpoint returned "
                                f"non-JSON response"
                            )
                    else:
                        logger.warning(
                            f"Pod {pod.metadata.name} health check failed "
                            f"with status {response.status_code}"
                        )
                
                except requests.exceptions.Timeout:
                    logger.warning(
                        f"Health check timeout for pod {pod.metadata.name}"
                    )
                    continue
                except requests.exceptions.RequestException as e:
                    logger.warning(
                        f"Failed to reach pod {pod.metadata.name}: {e}"
                    )
                    continue
            
            # Log results
            logger.info(
                f"Application health check results: "
                f"{healthy_pods}/{total_running_pods} pods healthy"
            )
            
            # Consider deployment healthy if at least one pod is healthy
            return healthy_pods > 0
            
        except Exception as e:
            logger.error(
                f"Error checking application health: {e}",
                exc_info=True
            )
            return False
    
    def save_deployment_state(self, state: DeploymentState) -> None:
        """
        Save deployment state to Redis with proper Enum serialization

        Stamps finished_at on the first save in a terminal status and keeps the
        active-deployment index in step with the status.
        """
        key = f"deployment:{state.deployment_id}"
        
        if state.status in TERMINAL_STATUSES and state.finished_at is None:
            state.finished_at = time.time()
        
        # Convert state to dict and explicitly handle Enums
        state_dict = asdict(state)
        state_dict['status'] = state.status.value  # Convert Enum to string
        if state.failure_type:
            state_dict['failure_type'] = state.failure_type.value  # Convert Enum to string
        
        try:
            previous = self.redis_client.set(
                key,
                json.dumps(state_dict),
                ex=STATE_TTL_SECONDS,
                get=True
            )
            
            audit_logger.log_event(
                action=AuditAction.STATE_SAVED,
                deployment_id=state.deployment_id,
                namespace=state.namespace,
                deployment_name=state.app_name,
                version=state.version,
                success=True,
                details={
                    "status": state.status.value,
                    "retry_count": state.retry_count
                }
            )
            
            logger.debug(f"Saved deployment state: {state.deployment_id}")
            
        except Exception as e:
            logger.error(f"Failed to save deployment state: {e}", exc_info=True)
            raise
        
        self._update_active_index(state)
        self._update_recent_index(state)
        self._record_outcome(state, previous)
    
    @staticmethod
    def _status_of(raw) -> Optional[DeploymentStatus]:
        """Status stored in a saved state document, or None if unreadable"""
        try:
            return DeploymentStatus(json.loads(raw)['status'])
        except (TypeError, ValueError, KeyError):
            return None
    
    def _record_outcome(self, state: DeploymentState, previous_raw) -> None:
        """
        Count a deployment when it moves into a terminal status

        SET ... GET hands back the document it replaced, so the transition is
        detected in the same round trip as the write. A duplicate delivery
        (terminal to the same terminal status) is not counted again, but a
        re-run that reopens the deployment and settles again is.
        """
        if state.status not in TERMINAL_STATUSES:
            return
        if self._status_of(previous_raw) in TERMINAL_STATUSES:
            return
        metrics.record_outcome(
            namespace=state.namespace,
            app=state.app_name,
            status=state.status.value,
            started_at=state.started_at,
            first_failure_at=state.first_failure_at,
            finished_at=state.finished_at
        )
    
    def _update_active_index(self, state: DeploymentState) -> None:
        """Track deployments that have not reached a terminal status"""
        member = f"{state.namespace}|{state.deployment_id}"
        try:
            if state.status in ACTIVE_STATUSES:
                score = state.started_at or state.timestamp
                self.redis_client.zadd(ACTIVE_INDEX_KEY, {member: score})
            else:
                self.redis_client.zrem(ACTIVE_INDEX_KEY, member)
        except redis.RedisError as e:
            logger.warning(f"Could not update the active deployment index: {e}")
    
    def _update_recent_index(self, state: DeploymentState) -> None:
        """
        Keep the newest deployments in a sorted set so history needs no key scan

        The set is capped and trimmed by age, so it stays small whatever the
        keyspace does. Entries whose state has expired are dropped when read.
        """
        member = f"{state.namespace}|{state.deployment_id}"
        try:
            self.redis_client.zadd(RECENT_INDEX_KEY, {member: state.timestamp})
            self.redis_client.zremrangebyscore(
                RECENT_INDEX_KEY, "-inf", time.time() - STATE_TTL_SECONDS
            )
            self.redis_client.zremrangebyrank(
                RECENT_INDEX_KEY, 0, -(RECENT_INDEX_LIMIT + 1)
            )
        except redis.RedisError as e:
            logger.warning(f"Could not update the recent deployment index: {e}")
    
    def active_deployment_counts(self) -> Dict[str, int]:
        """
        Count deployments that are still in flight, by namespace

        Entries older than the state TTL are dropped first, so a workflow that
        was cancelled without a terminal webhook does not stay active forever.
        """
        self.redis_client.zremrangebyscore(
            ACTIVE_INDEX_KEY, "-inf", time.time() - STATE_TTL_SECONDS
        )
        counts: Dict[str, int] = {}
        for member in self.redis_client.zrange(ACTIVE_INDEX_KEY, 0, -1):
            namespace = member.partition("|")[0]
            counts[namespace] = counts.get(namespace, 0) + 1
        return counts
    
    def record_deployment_started(
        self,
        deployment_id: str,
        namespace: str,
        deployment_name: str,
        version: str,
        metadata: Optional[Dict] = None
    ) -> StateTransition:
        """
        Persist an in_progress event

        A re-run of a deployment that already has state reopens it and keeps
        started_at, retry_count and previous_version, so the duration covers
        every attempt. previous_version is resolved at failure time, because
        the ReplicaSet fallback is only correct once the failed version exists.
        """
        state = self.get_deployment_state(deployment_id)
        previous_status = state.status if state else None
        now = time.time()
        
        if state is None:
            state = DeploymentState(
                deployment_id=deployment_id,
                namespace=namespace,
                app_name=deployment_name,
                version=version,
                status=DeploymentStatus.IN_PROGRESS,
                previous_version=None,
                retry_count=0,
                failure_type=None,
                timestamp=now,
                metadata={},
                started_at=now
            )
        else:
            state.status = DeploymentStatus.IN_PROGRESS
            state.version = version
            state.finished_at = None
            if state.started_at is None:
                state.started_at = now
        
        if metadata:
            state.metadata.update(metadata)
        
        self.save_deployment_state(state)
        return StateTransition(state, previous_status)
    
    def record_deployment_succeeded(
        self,
        deployment_id: str,
        namespace: str,
        deployment_name: str,
        version: str,
        metadata: Optional[Dict] = None
    ) -> StateTransition:
        """Persist a success event and remember the version as a rollback target"""
        state = self.get_deployment_state(deployment_id)
        previous_status = state.status if state else None
        
        if state is None:
            state = DeploymentState(
                deployment_id=deployment_id,
                namespace=namespace,
                app_name=deployment_name,
                version=version,
                status=DeploymentStatus.SUCCESS,
                previous_version=None,
                retry_count=0,
                failure_type=None,
                timestamp=time.time(),
                metadata={}
            )
        
        state.status = DeploymentStatus.SUCCESS
        if previous_status is not DeploymentStatus.SUCCESS:
            state.finished_at = None
        
        if metadata:
            state.metadata.update(metadata)
        
        self.save_deployment_state(state)
        self.save_successful_deployment_version(
            namespace=namespace,
            deployment_name=deployment_name,
            version=version
        )
        return StateTransition(state, previous_status)
    
    def handle_deployment_success(
        self,
        deployment_id: str,
        namespace: str,
        deployment_name: str,
        version: str,
        metadata: Optional[Dict] = None
    ) -> StateTransition:
        """
        The pipeline reports success: record it, or hold it for verification first

        Where verification applies the deployment becomes `verifying` and its
        version is not remembered as a rollback target until the checks pass. A
        repeated success event for a deployment already verifying, or already
        successful, changes nothing about its verification.
        """
        state = self.get_deployment_state(deployment_id)
        if state and state.status is DeploymentStatus.VERIFYING:
            return StateTransition(state, DeploymentStatus.VERIFYING)
        already_good = state is not None and state.status is DeploymentStatus.SUCCESS
        if already_good or not self.verification_applies(namespace):
            return self.record_deployment_succeeded(
                deployment_id, namespace, deployment_name, version, metadata
            )
        return self._begin_verification(
            state, deployment_id, namespace, deployment_name, version, metadata
        )
    
    def verification_applies(self, namespace: str) -> bool:
        """Whether a successful deployment in this namespace is verified before it counts"""
        return self.prometheus is not None and self.policy.verification.applies_to(namespace)
    
    def _begin_verification(
        self,
        state: Optional[DeploymentState],
        deployment_id: str,
        namespace: str,
        deployment_name: str,
        version: str,
        metadata: Optional[Dict]
    ) -> StateTransition:
        settings = self.policy.verification
        previous_status = state.status if state else None
        if state is None:
            state = DeploymentState(
                deployment_id=deployment_id,
                namespace=namespace,
                app_name=deployment_name,
                version=version,
                status=DeploymentStatus.VERIFYING,
                previous_version=None,
                retry_count=0,
                failure_type=None,
                timestamp=time.time(),
                metadata={}
            )
        now = time.time()
        state.status = DeploymentStatus.VERIFYING
        state.finished_at = None
        state.verification = {"started_at": now, "evaluations": 0, "streaks": {}, "last": {}}
        if metadata:
            state.metadata.update(metadata)
        self.save_deployment_state(state)
        self.jobs.enqueue(
            JOB_VERIFY,
            {'deployment_id': deployment_id},
            settings.warmup_seconds,
            f"{JOB_VERIFY}:{deployment_id}:{int(now)}"
        )
        logger.info(
            f"Verifying {deployment_name} {version} in {namespace}: "
            f"{settings.warmup_seconds}s warmup, {settings.bake_seconds}s bake"
        )
        return StateTransition(state, previous_status)
    
    def _run_verify_job(self, job: Job) -> None:
        """
        One evaluation round of a deployment's verification

        Progress lives in the deployment state, so any replica can run the next
        round and a restart loses nothing. The job defers itself until the
        deployment fails verification or the bake time passes.
        """
        state = self._load_state_for_job(job)
        if not self._job_is_current(job, state):
            return
        settings = self.policy.verification
        info = state.verification or {"started_at": time.time(), "evaluations": 0, "streaks": {}, "last": {}}
        
        live = self.get_live_version(state.namespace, state.app_name)
        if live is not None and live != state.version:
            self._finish_verification(state, "superseded", {"live_version": live})
            return
        if self.prometheus is None or not settings.applies_to(state.namespace):
            self._finish_verification(state, "skipped")
            return
        
        results = evaluate_checks(
            settings.checks, self.prometheus, state.namespace, state.app_name, settings.on_missing
        )
        for item in results:
            metrics.verification_checks_total.labels(check=item.name, result=item.result).inc()
        info["streaks"] = update_streaks(info.get("streaks", {}), results)
        info["evaluations"] = info.get("evaluations", 0) + 1
        info["last"] = {item.name: item.detail for item in results}
        state.verification = info
        
        failed = failed_checks(info["streaks"], settings.consecutive_breaches)
        if failed:
            self._fail_verification(state, failed, info)
            return
        if time.time() - info["started_at"] >= settings.bake_seconds:
            self._finish_verification(state, "passed", {"evaluations": info["evaluations"]})
            return
        self.save_deployment_state(state)
        raise JobDeferred(settings.interval_seconds)
    
    def _finish_verification(
        self,
        state: DeploymentState,
        outcome: str,
        details: Optional[Dict] = None
    ) -> None:
        """
        End verification without a failure and settle the deployment as successful

        A version that passed (or whose verification was skipped or abandoned)
        becomes the rollback target. One that was superseded by a newer
        deployment was never checked in isolation, so it does not.
        """
        started = (state.verification or {}).get("started_at")
        state.status = DeploymentStatus.SUCCESS
        self.save_deployment_state(state)
        if outcome != "superseded":
            self.save_successful_deployment_version(
                namespace=state.namespace,
                deployment_name=state.app_name,
                version=state.version
            )
        self._record_verification(state, outcome, started, details)
    
    def _fail_verification(self, state: DeploymentState, failed: list, info: Dict) -> None:
        """A check breached too often in a row: hand the deployment to the policy"""
        summary = "; ".join(f"{name}: {info['last'].get(name, '')}" for name in failed)
        self.save_deployment_state(state)
        self._record_verification(
            state, "failed", info.get("started_at"), {"checks": failed, "last": info.get("last", {})}
        )
        asyncio.run(self.handle_deployment_failure(
            state.deployment_id,
            state.namespace,
            state.app_name,
            state.version,
            FailureType.VERIFICATION_FAILURE,
            {"verification": summary}
        ))
    
    @staticmethod
    def _record_verification(
        state: DeploymentState,
        outcome: str,
        started: Optional[float],
        details: Optional[Dict]
    ) -> None:
        metrics.verifications_total.labels(namespace=state.namespace, outcome=outcome).inc()
        if started is not None:
            metrics.verification_duration_seconds.labels(outcome=outcome).observe(
                max(time.time() - started, 0)
            )
        audit_logger.log_verification_result(
            deployment_id=state.deployment_id,
            namespace=state.namespace,
            deployment_name=state.app_name,
            version=state.version,
            outcome=outcome,
            details=details
        )
    
    @staticmethod
    def _decode_state(raw: str) -> DeploymentState:
        """Rebuild a DeploymentState from its stored JSON, ignoring unknown fields"""
        known_fields = {f.name for f in fields(DeploymentState)}
        state_dict = {
            key: value for key, value in json.loads(raw).items()
            if key in known_fields
        }
        state_dict['status'] = DeploymentStatus(state_dict['status'])
        if state_dict.get('failure_type'):
            state_dict['failure_type'] = FailureType(state_dict['failure_type'])
        return DeploymentState(**state_dict)
    
    def get_deployment_state(self, deployment_id: str) -> Optional[DeploymentState]:
        """
        Retrieve deployment state from Redis with proper Enum deserialization        
        """
        key = f"deployment:{deployment_id}"
        
        try:
            data = self.redis_client.get(key)
            if data:
                state = self._decode_state(data)
                
                audit_logger.log_event(
                    action=AuditAction.STATE_RETRIEVED,
                    deployment_id=deployment_id,
                    success=True
                )
                
                return state
            
            return None
            
        except Exception as e:
            logger.error(
                f"Failed to retrieve deployment state for {deployment_id}: {e}",
                exc_info=True
            )
            return None
    
    def check_deployment_health(
        self,
        namespace: str,
        deployment_name: str,
        timeout: int = 300,
        deployment_id: Optional[str] = None,
        expected_generation: Optional[int] = None
    ) -> bool:
        """Run the health check and record its duration and result"""
        started = time.perf_counter()
        healthy = False
        try:
            healthy = self._wait_for_healthy_deployment(
                namespace,
                deployment_name,
                timeout,
                deployment_id,
                expected_generation
            )
            return healthy
        finally:
            metrics.record_health_check(
                namespace,
                deployment_name,
                healthy,
                time.perf_counter() - started
            )
    
    def _wait_for_healthy_deployment(
        self,
        namespace: str,
        deployment_name: str,
        timeout: int,
        deployment_id: Optional[str],
        expected_generation: Optional[int]
    ) -> bool:
        """
        Check if deployment is healthy (pods + application health)
        Properly handles application health check failures
        
        With expected_generation, pods only count once that generation has
        finished rolling out, so replicas of the old revision cannot pass.
        
        Returns True if all checks pass
        """
        start_time = time.time()
        app_health_failures = 0  # Track consecutive app health failures
        
        # Log health check start
        if deployment_id:
            audit_logger.log_health_check_started(
                deployment_id=deployment_id,
                namespace=namespace,
                deployment_name=deployment_name,
                timeout_seconds=timeout
            )
        
        while time.time() - start_time < timeout:
            try:
                deployment = self.k8s_apps.read_namespaced_deployment(
                    name=deployment_name,
                    namespace=namespace
                )
                
                replicas = deployment.spec.replicas
                ready_replicas = deployment.status.ready_replicas or 0
                
                rolled_out = (
                    expected_generation is None
                    or rollout_complete(deployment, expected_generation)
                )
                
                # Check if all pods are ready
                if rolled_out and ready_replicas == replicas:
                    # Additionally check application health endpoint
                    if self.check_application_health(namespace, deployment_name):
                        duration = time.time() - start_time
                        
                        logger.info(
                            f"Deployment {deployment_name} is fully healthy: "
                            f"{ready_replicas}/{replicas} pods ready, application responding"
                        )
                        
                        if deployment_id:
                            audit_logger.log_health_check_passed(
                                deployment_id=deployment_id,
                                namespace=namespace,
                                deployment_name=deployment_name,
                                duration_seconds=duration,
                                ready_replicas=ready_replicas,
                                desired_replicas=replicas
                            )
                        
                        return True
                    else:
                        app_health_failures += 1
                        logger.warning(
                            f"Pods ready but application health check failed "
                            f"({app_health_failures}/{self.max_app_health_failures})"
                        )
                        
                        # If too many consecutive failures, give up
                        if app_health_failures >= self.max_app_health_failures:
                            logger.error(
                                f"Application health check failed "
                                f"{app_health_failures} times - marking as unhealthy"
                            )
                            
                            if deployment_id:
                                audit_logger.log_health_check_failed(
                                    deployment_id=deployment_id,
                                    namespace=namespace,
                                    deployment_name=deployment_name,
                                    reason=f"Application health check failed {app_health_failures} times",
                                    ready_replicas=ready_replicas,
                                    desired_replicas=replicas
                                )
                            
                            return False
                else:
                    # Reset failure counter if pods aren't ready yet
                    app_health_failures = 0
                
                logger.info(
                    f"Waiting for deployment {deployment_name}: "
                    f"{ready_replicas}/{replicas} pods ready"
                )
                time.sleep(self.health_poll_seconds)
                
            except ApiException as e:
                logger.error(f"Error checking deployment health: {e}")
                
                if deployment_id:
                    audit_logger.log_health_check_failed(
                        deployment_id=deployment_id,
                        namespace=namespace,
                        deployment_name=deployment_name,
                        reason=f"API error: {str(e)}",
                        ready_replicas=0,
                        desired_replicas=0
                    )
                
                return False
        
        # Timeout reached
        logger.error(f"Deployment {deployment_name} health check timeout")
        
        if deployment_id:
            try:
                deployment = self.k8s_apps.read_namespaced_deployment(
                    name=deployment_name,
                    namespace=namespace
                )
                ready_replicas = deployment.status.ready_replicas or 0
                replicas = deployment.spec.replicas
            except:
                ready_replicas = 0
                replicas = 0
            
            audit_logger.log_health_check_failed(
                deployment_id=deployment_id,
                namespace=namespace,
                deployment_name=deployment_name,
                reason="Health check timeout",
                ready_replicas=ready_replicas,
                desired_replicas=replicas
            )
        
        return False
    
    def get_live_version(
        self,
        namespace: str,
        deployment_name: str
    ) -> Optional[str]:
        """
        Read the image tag the Deployment is running now

        The tag names the version, with or without a digest behind it. Returns
        None when the image has no tag.
        Raises ApiException or ContainerNotFoundError when it cannot be read.
        """
        deployment = self.k8s_apps.read_namespaced_deployment(
            name=deployment_name,
            namespace=namespace
        )
        container = find_container(deployment, deployment_name)
        return split_image_reference(container.image).tag
    
    def find_deployed_image(
        self,
        namespace: str,
        deployment_name: str,
        container_name: str,
        repository: str,
        tag: str
    ) -> Optional[str]:
        """
        The exact image reference the Deployment last ran under a tag

        Read from its ReplicaSets, newest revision first, so a rollback reuses
        the digest that ran instead of whatever the tag points at now. Returns
        None when no ReplicaSet ran that tag or they cannot be listed.
        """
        try:
            replicasets = self.k8s_apps.list_namespaced_replica_set(
                namespace=namespace,
                label_selector=f"app={deployment_name}"
            )
            newest_first = sorted(
                replicasets.items,
                key=lambda rs: int(
                    (rs.metadata.annotations or {}).get(REVISION_ANNOTATION, 0)
                ),
                reverse=True
            )
            for replicaset in newest_first:
                for container in replicaset.spec.template.spec.containers:
                    reference = split_image_reference(container.image)
                    if (container.name, reference.repository, reference.tag) == (
                        container_name, repository, tag
                    ):
                        return container.image
        except Exception as e:
            logger.warning(
                f"Cannot read the image history of {namespace}/{deployment_name}: {e}"
            )
        return None
    
    def save_successful_deployment_version(
        self,
        namespace: str,
        deployment_name: str,
        version: str
    ):
        """
        Store successful deployment version for future rollbacks
        Called when deployment succeeds
        """
        redis_key = f"last_successful:{namespace}:{deployment_name}"
        
        try:
            self.redis_client.set(redis_key, version)
            
            logger.info(
                f"Saved successful version {version} for {namespace}/{deployment_name}"
            )
            
            audit_logger.log_event(
                action=AuditAction.STATE_SAVED,
                namespace=namespace,
                deployment_name=deployment_name,
                version=version,
                success=True,
                details={"type": "successful_version"}
            )
            
        except Exception as e:
            logger.error(
                f"Failed to save successful version: {e}",
                exc_info=True
            )
    
    def get_previous_version(
        self,
        namespace: str,
        deployment_name: str
    ) -> Optional[str]:
        """
        Get previous successful deployment version with multiple fallback strategies
        
        FIXED: More robust version tracking with Redis caching
        """
        # Strategy 1: Check Redis for last successful deployment
        redis_key = f"last_successful:{namespace}:{deployment_name}"
        
        try:
            cached_version = self.redis_client.get(redis_key)
            if cached_version:
                logger.info(
                    f"Found previous version in Redis: {cached_version}"
                )
                return cached_version
        except Exception as e:
            logger.warning(f"Error checking Redis for previous version: {e}")
        
        # Strategy 2: Check ReplicaSets with validation
        try:
            replicasets = self.k8s_apps.list_namespaced_replica_set(
                namespace=namespace,
                label_selector=f"app={deployment_name}"
            )
            
            # Filter for ReplicaSets with version labels
            versioned_rs = [
                rs for rs in replicasets.items
                if rs.metadata.labels and 'version' in rs.metadata.labels
            ]
            
            if not versioned_rs:
                logger.warning(
                    f"No versioned ReplicaSets found for {deployment_name}"
                )
                return None
            
            # Sort by creation time
            sorted_rs = sorted(
                versioned_rs,
                key=lambda x: x.metadata.creation_timestamp,
                reverse=True
            )
            
            # Return second most recent version (if available)
            if len(sorted_rs) >= 2:
                previous_version = sorted_rs[1].metadata.labels.get('version')
                logger.info(
                    f"Found previous version from ReplicaSets: {previous_version}"
                )
                return previous_version
            
            # If only one ReplicaSet exists, can't rollback
            logger.warning(
                f"Only one ReplicaSet found for {deployment_name} - "
                f"cannot determine previous version"
            )
            return None
            
        except ApiException as e:
            logger.error(
                f"Error getting previous version from Kubernetes: {e}"
            )
            return None
    
    def rollback_deployment(
        self,
        namespace: str,
        deployment_name: str,
        target_version: str,
        deployment_id: Optional[str] = None,
        reason: str = "retries exhausted",
        timeout: int = 300
    ) -> bool:
        """
        Rollback deployment to a previous version with full audit trail

        Patches only the container image and version labels, then waits for
        the new revision to finish rolling out and report healthy.
        """
        start_time = time.time()
        current_version = "unknown"
        
        try:
            deployment = self.k8s_apps.read_namespaced_deployment(
                name=deployment_name,
                namespace=namespace
            )
            container = find_container(deployment, deployment_name)
            current_reference = split_image_reference(container.image)
            current_version = current_reference.tag or "unknown"
            target_image = self.find_deployed_image(
                namespace,
                deployment_name,
                container.name,
                current_reference.repository,
                target_version
            ) or with_tag(container.image, target_version)
            
            logger.info(
                f"Rolling back {deployment_name} from {current_version} "
                f"to version {target_version}"
            )
            
            if deployment_id:
                audit_logger.log_rollback_initiated(
                    deployment_id=deployment_id,
                    namespace=namespace,
                    deployment_name=deployment_name,
                    current_version=current_version,
                    target_version=target_version,
                    reason=reason
                )
            
            patched = self.k8s_apps.patch_namespaced_deployment(
                name=deployment_name,
                namespace=namespace,
                body={
                    "metadata": {"labels": {"version": target_version}},
                    "spec": {"template": {
                        "metadata": {"labels": {"version": target_version}},
                        "spec": {"containers": [
                            {"name": container.name, "image": target_image}
                        ]}
                    }}
                }
            )
            
            patched_image = find_container(patched, deployment_name).image
            if patched_image != target_image:
                raise RollbackError(
                    f"Deployment runs {patched_image} after the patch, "
                    f"expected {target_image}"
                )
            
            logger.info(f"Rollback initiated for {deployment_name}")
            
            # Wait for rollback to complete
            if self.check_deployment_health(
                namespace,
                deployment_name,
                timeout=timeout,
                deployment_id=deployment_id,
                expected_generation=patched.metadata.generation
            ):
                duration = time.time() - start_time
                
                logger.info(
                    f"Rollback successful for {deployment_name} "
                    f"({duration:.2f}s)"
                )
                
                if deployment_id:
                    audit_logger.log_rollback_completed(
                        deployment_id=deployment_id,
                        namespace=namespace,
                        deployment_name=deployment_name,
                        target_version=target_version,
                        duration_seconds=duration
                    )
                
                return True
            else:
                logger.error(f"Rollback failed for {deployment_name}")
                
                if deployment_id:
                    audit_logger.log_rollback_failed(
                        deployment_id=deployment_id,
                        namespace=namespace,
                        deployment_name=deployment_name,
                        target_version=target_version,
                        error="Health check failed after rollback"
                    )
                
                return False
                
        except Exception as e:
            logger.exception(
                f"Error during rollback of {deployment_name} from {current_version}"
            )
            
            if deployment_id:
                audit_logger.log_rollback_failed(
                    deployment_id=deployment_id,
                    namespace=namespace,
                    deployment_name=deployment_name,
                    target_version=target_version,
                    error=f"{type(e).__name__}: {e}"
                )
            
            return False
    
    def rerun_workflow(self, workflow_run_id: str) -> None:
        """
        Ask GitHub to re-run a workflow

        Returns when GitHub accepted the request. Raises GitHubRetryableError
        when a later attempt may succeed (network trouble, rate limits, server
        errors, and 403 or 409 while the run is still in progress) and
        PermanentJobError when no retry can help.
        """
        if not self.github_token or not self.github_repo:
            raise PermanentJobError(
                "GITHUB_TOKEN or GITHUB_REPO is not configured, so workflows cannot be re-run"
            )
        
        url = (
            f"https://api.github.com/repos/{self.github_repo}/"
            f"actions/runs/{workflow_run_id}/rerun"
        )
        headers = {
            "Authorization": f"Bearer {self.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"
        }
        
        try:
            response = requests.post(url, headers=headers, timeout=10)
        except requests.exceptions.RequestException as e:
            metrics.github_api_requests_total.labels(endpoint="rerun", code="error").inc()
            raise GitHubRetryableError(f"GitHub API request failed: {e}") from e
        
        code = response.status_code
        metrics.github_api_requests_total.labels(endpoint="rerun", code=str(code)).inc()
        
        if code == 201:
            logger.info(f"Triggered workflow re-run: {workflow_run_id}")
            return
        if code in GITHUB_RETRYABLE_CODES or code >= 500:
            raise GitHubRetryableError(
                f"GitHub answered {code} for the re-run of {workflow_run_id}: "
                f"the run may still be in progress, or the token may lack "
                f"'actions: write' ({response.text[:200]})"
            )
        raise PermanentJobError(
            f"GitHub refused the re-run of {workflow_run_id} with {code}: {response.text[:200]}"
        )
    
    def job_handlers(self) -> Dict[str, Any]:
        """Handlers for the job kinds this orchestrator enqueues"""
        return {
            JOB_RETRY_RERUN: self._run_retry_job,
            JOB_ROLLBACK: self._run_rollback_job,
            JOB_NOTIFY: self._run_notify_job,
            JOB_VERIFY: self._run_verify_job,
        }
    
    def _job_is_current(self, job: Job, state: Optional[DeploymentState]) -> bool:
        """
        True while the deployment is still waiting for this very job

        A job queued earlier in a failure sequence must not act, or mark the
        deployment failed, after the deployment moved on to a later step.
        """
        if state is None:
            return False
        if job.kind == JOB_RETRY_RERUN:
            return (
                state.status is DeploymentStatus.RETRY_SCHEDULED
                and state.retry_count == job.payload.get("retry_count")
            )
        if job.kind == JOB_ROLLBACK:
            return state.status is DeploymentStatus.ROLLING_BACK
        if job.kind == JOB_VERIFY:
            return state.status is DeploymentStatus.VERIFYING
        return False
    
    def _load_state_for_job(self, job: Job) -> Optional[DeploymentState]:
        """Read the job's deployment, letting Redis errors propagate so the job retries"""
        raw = self.redis_client.get(f"deployment:{job.payload.get('deployment_id')}")
        return self._decode_state(raw) if raw is not None else None
    
    def _notify(
        self,
        state: DeploymentState,
        event: str,
        severity: str,
        title: str,
        message: str
    ) -> None:
        """Queue an alert for every configured channel; never raises"""
        self.alerter.dispatch(
            Alert(
                event=event,
                severity=severity,
                title=title,
                message=message,
                deployment_id=state.deployment_id,
                namespace=state.namespace,
                app_name=state.app_name,
                version=state.version,
                previous_version=state.previous_version,
                commit=state.metadata.get('commit'),
                failure_type=state.failure_type.value if state.failure_type else None
            ),
            retry_count=state.retry_count
        )
    
    def _run_notify_job(self, job: Job) -> None:
        payload = job.payload["alert"]
        outcome = self.alerter.deliver(job.payload["channel"], payload)
        if outcome == "sent":
            audit_logger.log_alert_sent(
                deployment_id=payload["deployment_id"],
                namespace=payload["namespace"],
                deployment_name=payload["app_name"],
                version=payload["version"],
                channel=job.payload["channel"],
                event=payload["event"]
            )
    
    def _run_retry_job(self, job: Job) -> None:
        if not self._job_is_current(job, self._load_state_for_job(job)):
            logger.info(f"Retry job {job.id} is out of date; not re-running the workflow")
            return
        self.rerun_workflow(job.payload["workflow_run_id"])
    
    def _run_rollback_job(self, job: Job) -> None:
        """
        Execute a scheduled rollback

        Holds the per-application lock for the whole rollback. The failed
        version must still be live. A job that is being retried (an earlier
        attempt may have died after patching) also accepts the target version
        as live and goes on to verify it. A first attempt that finds the target
        live means another rollback already did the work, so it is skipped.
        """
        payload = job.payload
        namespace = payload["namespace"]
        deployment_name = payload["deployment_name"]
        target_version = payload["target_version"]
        
        lock = self.locks.acquire(namespace, deployment_name)
        if lock is None:
            raise JobDeferred(
                LOCK_RETRY_SECONDS,
                f"another rollback of {namespace}/{deployment_name} is in progress"
            )
        
        with lock:
            state = self._load_state_for_job(job)
            if not self._job_is_current(job, state):
                logger.info(f"Rollback job {job.id} is out of date; nothing to roll back")
                return
            
            resume_version = target_version if job.attempts > 1 else None
            if self._assess_rollback(state, payload["version"], resume_version=resume_version):
                return
            
            success = self.rollback_deployment(
                namespace,
                deployment_name,
                target_version,
                deployment_id=state.deployment_id,
                timeout=payload.get("verify_timeout_seconds", 300)
            )
            
            if success:
                state.status = DeploymentStatus.ROLLED_BACK
                self.save_deployment_state(state)
                self._remember_rollback(state, payload["version"])
                metrics.rollbacks_total.labels(
                    namespace=namespace,
                    reason=state.failure_type.value if state.failure_type else "unknown"
                ).inc()
                self._notify(
                    state, "rolled_back", "warning",
                    f"{deployment_name} {payload['version']} was rolled back to "
                    f"{target_version} in {namespace}",
                    f"Version {payload['version']} kept failing "
                    f"({state.failure_type.value if state.failure_type else 'unknown'}). "
                    f"{deployment_name} is running {target_version} again."
                )
            else:
                state.status = DeploymentStatus.FAILED
                self.save_deployment_state(state)
                audit_logger.log_manual_intervention_required(
                    deployment_id=state.deployment_id,
                    namespace=namespace,
                    deployment_name=deployment_name,
                    version=payload["version"],
                    reason="Rollback failed after exceeding retry threshold"
                )
                self._notify(
                    state, "rollback_failed", "critical",
                    f"Rollback of {deployment_name} to {target_version} failed in {namespace}",
                    f"Version {payload['version']} failed and the rollback to "
                    f"{target_version} did not become healthy. Manual intervention is required."
                )
    
    def handle_dead_job(self, job: Job, error: Exception) -> None:
        """A job ran out of attempts: fail the deployment it was working for"""
        if job.kind == JOB_NOTIFY:
            logger.error(
                f"Alert to {job.payload.get('channel')} abandoned after "
                f"{job.attempts} attempts: {error}"
            )
            return
        state = self._load_state_for_job(job)
        if state is None:
            return
        if job.kind == JOB_VERIFY:
            if self._job_is_current(job, state):
                self._finish_verification(state, "error")
                self._notify(
                    state, "verification_abandoned", "warning",
                    f"Verification of {state.app_name} {state.version} in {state.namespace} gave up",
                    f"The verification job failed {job.attempts} times: {error}. The version was "
                    f"recorded as good without being verified."
                )
            return
        if self._job_is_current(job, state):
            state.status = DeploymentStatus.FAILED
            self.save_deployment_state(state)
            self._notify(
                state, "job_abandoned", "critical",
                f"Recovery of {state.app_name} {state.version} in {state.namespace} gave up",
                f"The {job.kind} job failed {job.attempts} times: {error}. "
                f"Manual intervention is required."
            )
        audit_logger.log_manual_intervention_required(
            deployment_id=state.deployment_id,
            namespace=state.namespace,
            deployment_name=state.app_name,
            version=state.version,
            reason=f"{job.kind} job abandoned after {job.attempts} attempts: {error}"
        )
    
    def diagnose_failure(
        self,
        namespace: str,
        deployment_name: str,
        version: str
    ) -> Optional[Diagnosis]:
        """
        Read the pods and the Deployment and say why the rollout failed

        Best effort: the diagnosis only refines a decision, so any trouble
        reading the cluster means no diagnosis and the policy applies as written.
        """
        try:
            pods = self.k8s_core.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"app={deployment_name}"
            )
            deployment = self.k8s_apps.read_namespaced_deployment(
                name=deployment_name,
                namespace=namespace
            )
            return diagnose(pods.items, deployment, version)
        except Exception as e:  # noqa: BLE001 - never let diagnosis block recovery
            logger.warning(f"Could not diagnose {namespace}/{deployment_name}: {e}")
            return None
    
    async def handle_deployment_failure(
        self,
        deployment_id: str,
        namespace: str,
        deployment_name: str,
        version: str,
        failure_type: FailureType,
        metadata: Optional[Dict] = None
    ) -> Dict:
        """
        Decide how to recover from a failed deployment and schedule it

        Retries and rollbacks run later as durable jobs, so this returns as
        soon as the decision is saved and the job is queued.

        Args:
            metadata: Webhook metadata (e.g. workflow_run_id) merged into the
                deployment state before the retry decision is made
        """
        decision_started = time.perf_counter()
        
        # Log failure detection
        audit_logger.log_failure_detected(
            deployment_id=deployment_id,
            namespace=namespace,
            deployment_name=deployment_name,
            version=version,
            failure_type=failure_type.value,
            retry_count=0
        )
        
        # Get or create deployment state
        state = await asyncio.to_thread(self.get_deployment_state, deployment_id)
        if not state:
            state = DeploymentState(
                deployment_id=deployment_id,
                namespace=namespace,
                app_name=deployment_name,
                version=version,
                status=DeploymentStatus.FAILED,
                previous_version=None,
                retry_count=0,
                failure_type=failure_type,
                timestamp=time.time(),
                metadata={}
            )
        
        if state.previous_version is None:
            state.previous_version = await asyncio.to_thread(
                self.get_previous_version, namespace, deployment_name
            )
        
        if metadata:
            state.metadata.update(metadata)
        
        if state.first_failure_at is None:
            state.first_failure_at = time.time()
            metrics.record_detection(
                namespace, deployment_name, state.started_at, state.first_failure_at
            )
        
        if not state.attempts and state.retry_count and state.failure_type:
            state.attempts = {state.failure_type.value: state.retry_count}
        state.retry_count += 1
        state.failure_type = failure_type
        attempt = state.attempts.get(failure_type.value, 0) + 1
        state.attempts[failure_type.value] = attempt
        
        diagnosis = None
        if failure_type not in NON_ROLLBACK_FAILURES:
            diagnosis = await asyncio.to_thread(
                self.diagnose_failure, namespace, deployment_name, version
            )
            if diagnosis:
                state.diagnosis = diagnosis.reason
                metrics.failure_diagnoses_total.labels(
                    namespace=namespace, reason=diagnosis.metric_reason
                ).inc()
        
        rule = self.policy.rule_for(
            namespace, deployment_name, failure_type.value
        ).capped(self.max_retries)
        workflow_run_id = state.metadata.get('workflow_run_id')
        decision = decide(
            rule,
            attempt,
            can_retry=bool(workflow_run_id),
            has_rollback_target=bool(state.previous_version) and state.previous_version != version,
            diagnosis=diagnosis
        )
        metrics.policy_decisions_total.labels(
            failure_type=failure_type.value,
            action=decision.action.value,
            reason=decision.reason.value
        ).inc()
        audit_logger.log_policy_decision(
            deployment_id=deployment_id,
            namespace=namespace,
            deployment_name=deployment_name,
            version=version,
            failure_type=failure_type.value,
            attempt=attempt,
            decision=decision.action.value,
            reason=decision.reason.value,
            detail=decision.detail,
            diagnosis=state.diagnosis
        )
        
        if decision.action is Action.RETRY:
            self._observe_decision(decision_started)
            return await self._schedule_retry(state, attempt, rule.max_attempts, workflow_run_id)
        
        if decision.action is Action.ROLLBACK:
            paused = await asyncio.to_thread(self._circuit_breaker_reason, state)
            if paused:
                self._observe_decision(decision_started)
                return await asyncio.to_thread(self._alert, state, version, paused)
            blocked = await asyncio.to_thread(self._assess_rollback, state, version)
            self._observe_decision(decision_started)
            if blocked:
                return blocked
            return await self._schedule_rollback(state, version)
        
        self._observe_decision(decision_started)
        return await asyncio.to_thread(
            self._alert, state, version, self._alert_reason(state, failure_type, decision)
        )
    
    async def _schedule_retry(
        self,
        state: DeploymentState,
        attempt: int,
        max_attempts: int,
        workflow_run_id: str
    ) -> Dict:
        """Save the retry decision and queue the workflow re-run after its backoff"""
        backoff_delay = self.calculate_backoff(attempt)
        logger.info(
            f"Retrying deployment (attempt {attempt}/{max_attempts}) "
            f"with {backoff_delay}s backoff"
        )
        
        audit_logger.log_retry_initiated(
            deployment_id=state.deployment_id,
            namespace=state.namespace,
            deployment_name=state.app_name,
            version=state.version,
            retry_count=state.retry_count,
            backoff_seconds=backoff_delay
        )
        
        state.status = DeploymentStatus.RETRY_SCHEDULED
        await asyncio.to_thread(self.save_deployment_state, state)
        await asyncio.to_thread(
            self.jobs.enqueue,
            JOB_RETRY_RERUN,
            {
                'deployment_id': state.deployment_id,
                'workflow_run_id': workflow_run_id,
                'retry_count': state.retry_count
            },
            backoff_delay,
            f"{JOB_RETRY_RERUN}:{state.deployment_id}:{state.retry_count}"
        )
        
        return {
            'action': 'retry',
            'retry_count': state.retry_count,
            'backoff_seconds': backoff_delay,
            'workflow_run_id': workflow_run_id,
            'message': (
                f'Retry {attempt}/{max_attempts} scheduled '
                f'in {backoff_delay}s'
            )
        }
    
    async def _schedule_rollback(self, state: DeploymentState, version: str) -> Dict:
        """Save the rollback decision and queue the rollback job, due at once"""
        logger.warning(
            f"Scheduling rollback of {state.app_name} {version} to {state.previous_version} "
            f"after failure {state.retry_count}"
        )
        
        state.status = DeploymentStatus.ROLLING_BACK
        await asyncio.to_thread(self.save_deployment_state, state)
        await asyncio.to_thread(
            self.jobs.enqueue,
            JOB_ROLLBACK,
            {
                'deployment_id': state.deployment_id,
                'namespace': state.namespace,
                'deployment_name': state.app_name,
                'version': version,
                'target_version': state.previous_version,
                'verify_timeout_seconds': self.policy.rollback.verify_timeout_seconds
            },
            0,
            f"{JOB_ROLLBACK}:{state.deployment_id}:{state.retry_count}"
        )
        
        return {
            'action': 'rollback',
            'previous_version': state.previous_version,
            'message': f'Rollback to version {state.previous_version} scheduled'
        }
    
    def _circuit_breaker_reason(self, state: DeploymentState) -> Optional[str]:
        """The reason automatic rollback is paused for this application, or None"""
        limits = self.policy.circuit_breaker
        breaker = self.guards.breaker(
            state.namespace, state.app_name, limits.max_rollbacks, limits.window_seconds
        )
        if not breaker.open:
            return None
        metrics.circuit_breaker_trips_total.labels(namespace=state.namespace).inc()
        audit_logger.log_circuit_breaker_open(
            deployment_id=state.deployment_id,
            namespace=state.namespace,
            deployment_name=state.app_name,
            version=state.version,
            rollbacks=breaker.rollbacks,
            window_seconds=breaker.window_seconds
        )
        return (
            f"Circuit breaker open: {state.app_name} was rolled back {breaker.rollbacks} "
            f"times in the last {breaker.window_seconds // 60} minutes, so automatic "
            f"rollback is paused until the rollbacks age out of that window"
        )
    
    def _remember_rollback(self, state: DeploymentState, failed_version: str) -> None:
        """Count the rollback for the circuit breaker and freeze the failed version"""
        settings = self.policy.rollback
        try:
            self.guards.record_rollback(
                state.namespace, state.app_name, state.deployment_id,
                self.policy.circuit_breaker.window_seconds
            )
            if not settings.freeze_failed_version:
                return
            reason = (
                f"rolled back after "
                f"{state.failure_type.value if state.failure_type else 'a failure'}"
            )
            self.guards.deny(
                state.namespace, state.app_name, failed_version,
                settings.deny_ttl_seconds, reason, state.deployment_id
            )
        except redis.RedisError as e:
            logger.error(f"Could not record the rollback of {state.deployment_id} in the guards: {e}")
            return
        metrics.version_denials_total.labels(namespace=state.namespace, outcome="frozen").inc()
        audit_logger.log_version_denied(
            deployment_id=state.deployment_id,
            namespace=state.namespace,
            deployment_name=state.app_name,
            version=failed_version,
            outcome="frozen",
            reason=reason
        )
    
    def check_version_denied(
        self,
        deployment_id: str,
        namespace: str,
        deployment_name: str,
        version: str,
        metadata: Optional[Dict] = None
    ) -> Optional[Dict]:
        """
        The deny-list entry when a pipeline starts deploying a frozen version

        Counts, audits and alerts the refusal. Nothing is persisted for the
        refused deployment, so it never shows as active or counts as an outcome.
        """
        entry = self.guards.denied(namespace, deployment_name, version)
        if entry is None:
            return None
        metrics.version_denials_total.labels(namespace=namespace, outcome="refused").inc()
        audit_logger.log_version_denied(
            deployment_id=deployment_id,
            namespace=namespace,
            deployment_name=deployment_name,
            version=version,
            outcome="refused",
            reason=entry["reason"]
        )
        refused = DeploymentState(
            deployment_id=deployment_id,
            namespace=namespace,
            app_name=deployment_name,
            version=version,
            status=DeploymentStatus.FAILED,
            previous_version=None,
            retry_count=0,
            failure_type=None,
            timestamp=time.time(),
            metadata=dict(metadata or {})
        )
        self._notify(
            refused, "version_denied", "warning",
            f"{deployment_name} {version} was refused in {namespace}",
            f"{version} was rolled back earlier ({entry['reason']}) and is on the deny-list. "
            f"The pipeline must not deploy it again."
        )
        return entry
    
    def get_automation_status(self, namespace: str, deployment_name: str) -> Dict:
        """Circuit breaker and deny-list state for one application"""
        limits = self.policy.circuit_breaker
        breaker = self.guards.breaker(
            namespace, deployment_name, limits.max_rollbacks, limits.window_seconds
        )
        return {
            'circuit_breaker': {
                'open': breaker.open,
                'rollbacks_in_window': breaker.rollbacks,
                'max_rollbacks': breaker.max_rollbacks,
                'window_seconds': breaker.window_seconds
            },
            'denied_versions': self.guards.denied_versions(namespace, deployment_name)
        }
    
    @staticmethod
    def _alert_reason(
        state: DeploymentState,
        failure_type: FailureType,
        decision: Decision
    ) -> str:
        """The sentence that tells a human why Mana is not recovering by itself"""
        name = failure_type.value
        if decision.reason is Reason.NO_ROLLBACK_TARGET:
            text = (
                "The last successful version is the failed version, so there is "
                "nothing to roll back to"
                if state.previous_version and state.previous_version == state.version
                else "No previous version is known, so there is nothing to roll back to"
            )
        elif failure_type in NON_ROLLBACK_FAILURES:
            text = (
                f"{name} happened before anything was deployed, so there is "
                f"nothing to roll back"
            )
        elif decision.reason is Reason.RETRY_UNAVAILABLE:
            text = "Cannot retry - the failure webhook carried no workflow_run_id"
        elif decision.reason is Reason.DETERMINISTIC:
            text = f"{decision.detail}, and the policy does not allow a rollback"
        elif decision.reason is Reason.RETRIES_EXHAUSTED:
            text = f"{name} retries are used up and the policy does not allow a rollback"
        else:
            text = f"The policy for {name} is to alert"
        if state.diagnosis and state.diagnosis not in text:
            text += f" (diagnosis: {state.diagnosis})"
        return text
    
    @staticmethod
    def _observe_decision(started: float) -> None:
        metrics.rollback_decision_duration_seconds.observe(time.perf_counter() - started)
    
    def _alert(self, state: DeploymentState, version: str, reason: str) -> Dict:
        """Mark the deployment failed and ask for manual intervention"""
        state.status = DeploymentStatus.FAILED
        self.save_deployment_state(state)
        
        audit_logger.log_manual_intervention_required(
            deployment_id=state.deployment_id,
            namespace=state.namespace,
            deployment_name=state.app_name,
            version=version,
            reason=reason
        )
        self._notify(
            state, "manual_intervention", "critical",
            f"{state.app_name} {version} failed in {state.namespace}: manual intervention needed",
            reason
        )
        
        return {
            'action': 'alert',
            'message': f'{reason} - manual intervention required'
        }
    
    def _assess_rollback(
        self,
        state: DeploymentState,
        version: str,
        resume_version: Optional[str] = None
    ) -> Optional[Dict]:
        """
        Check that the failed version is the one running before rolling back

        Returns the response to send instead of rolling back, or None when the
        rollback may go ahead. With resume_version, a live version equal to it
        also lets the rollback go ahead: an earlier attempt already patched the
        Deployment and only verification is left.
        """
        try:
            live_version = self.get_live_version(state.namespace, state.app_name)
        except ApiException as e:
            return self._alert(
                state, version,
                f"Cannot read the live version (Kubernetes API error {e.status})"
            )
        except ContainerNotFoundError as e:
            return self._alert(state, version, f"Cannot read the live version: {e}")
        
        if live_version is None:
            return self._alert(
                state, version,
                "Live image is not addressed by tag, so it cannot be matched "
                "to the failed version"
            )
        
        if resume_version is not None and live_version == resume_version:
            return None
        
        if live_version != version:
            logger.warning(
                f"Skipping rollback: live version {live_version} is not the "
                f"failed version {version}"
            )
            state.status = DeploymentStatus.FAILED
            self.save_deployment_state(state)
            audit_logger.log_rollback_skipped(
                deployment_id=state.deployment_id,
                namespace=state.namespace,
                deployment_name=state.app_name,
                failed_version=version,
                live_version=live_version
            )
            return {
                'action': 'skip',
                'live_version': live_version,
                'message': (
                    f'Live version {live_version} is not the failed version '
                    f'{version}; rollback skipped'
                )
            }
        
        return None
    
    def get_deployment_metrics(
        self,
        namespace: str,
        deployment_name: str
    ) -> Dict:
        """Get deployment metrics for monitoring"""
        try:
            deployment = self.k8s_apps.read_namespaced_deployment(
                name=deployment_name,
                namespace=namespace
            )
            
            return {
                'replicas': deployment.spec.replicas,
                'ready_replicas': deployment.status.ready_replicas or 0,
                'available_replicas': deployment.status.available_replicas or 0,
                'unavailable_replicas': deployment.status.unavailable_replicas or 0,
                'conditions': [
                    {
                        'type': cond.type,
                        'status': cond.status,
                        'reason': cond.reason
                    }
                    for cond in (deployment.status.conditions or [])
                ]
            }
        except ApiException as e:
            logger.error(f"Error getting deployment metrics: {e}")
            return {}
    
    def get_recent_deployments(
        self,
        namespace: Optional[str] = None,
        limit: int = 10
    ) -> List[DeploymentState]:
        """
        Get the newest deployment states, optionally for one namespace

        Reads the recent-deployments index instead of scanning every key, and
        loads states a page at a time until the limit is reached.
        """
        members = self.redis_client.zrevrange(RECENT_INDEX_KEY, 0, -1)
        wanted = [
            member for member in members
            if namespace is None or member.partition('|')[0] == namespace
        ]
        
        states: List[DeploymentState] = []
        expired: List[str] = []
        for start in range(0, len(wanted), RECENT_PAGE_SIZE):
            page = wanted[start:start + RECENT_PAGE_SIZE]
            raw_states = self.redis_client.mget(
                [f"deployment:{member.partition('|')[2]}" for member in page]
            )
            for member, raw in zip(page, raw_states):
                if raw is None:
                    expired.append(member)
                    continue
                try:
                    states.append(self._decode_state(raw))
                except (ValueError, KeyError, TypeError) as e:
                    logger.warning(f"Skipping unreadable state {member}: {e}")
            if len(states) >= limit:
                break
        
        if expired:
            self.redis_client.zrem(RECENT_INDEX_KEY, *expired)
        
        states.sort(key=lambda state: state.timestamp, reverse=True)
        return states[:limit]
