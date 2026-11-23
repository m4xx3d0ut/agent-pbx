"""Owner-only maintenance of one legacy Debug selection across transport modes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
import math
import re
from typing import Annotated, Any

from pydantic import Field

from .workerbee_backend_adapter import WorkerBeeBackendAdapter
from .workerbee_cutover import WorkerBeeCutover, WorkerBeeCutoverError
from .workerbee_edge_composition import EDGE_CONFIG_PREFIX, ManagedEdgeAdapter, ManagedEdgePeer
from .workerbee_managed_edge import Digest, EdgeIdentity, EdgeRecord
from .workerbee_runtime_identity import (
    WorkerBeeRuntimeSelection,
    decode_runtime_selection,
    make_runtime_selection,
    runtime_fingerprint,
)

ADOPTION_KIND = "agent-pbx.workerbee-managed-debug-adoption/v1"
_PREPUBLISH = {"adoption_draining", "adoption_prepared"}


class LegacyDebugObservation(EdgeRecord):
    """Measurements from the legacy route under the independent owner fence."""

    selection_fingerprint: Digest
    identity: EdgeIdentity


class AdoptionPeerPin(EdgeRecord):
    endpoint: Annotated[str, Field(min_length=1, max_length=256)]
    server_sha256: Digest
    identity: EdgeIdentity

    @classmethod
    def from_peer(cls, peer: ManagedEdgePeer) -> AdoptionPeerPin:
        return cls(endpoint=peer.endpoint, server_sha256=peer.server_sha256, identity=peer.identity)


class AdoptionPeerPins(EdgeRecord):
    oss: AdoptionPeerPin
    platform_debug: AdoptionPeerPin


@dataclass(frozen=True, slots=True)
class ManagedAdoptionApproval:
    """Exact reviewed operands delivered by the trusted local controller."""

    transaction_id: str
    controller: str
    source: WorkerBeeRuntimeSelection
    legacy: LegacyDebugObservation
    peers: AdoptionPeerPins
    issued_at: float
    expires_at: float


LegacyOwnerFence = Callable[[], AbstractContextManager[LegacyDebugObservation]]


def _refusal(code: str, message: str) -> WorkerBeeCutoverError:
    return WorkerBeeCutoverError(f"WORKERBEE_ADOPTION_{code}", message)


class WorkerBeeManagedAdoption:
    """Local controller seam with no HTTP, CLI, or manifest entry point."""

    def __init__(
        self, cutover: WorkerBeeCutover, adapter: WorkerBeeBackendAdapter, *,
        impact: Callable[[], Mapping[str, Any]], invalidate: Callable[[], None],
        clock: Callable[[], float], approval_ttl: float, drain_timeout: float,
    ) -> None:
        self.cutover = cutover
        self.edge = adapter if isinstance(adapter, ManagedEdgeAdapter) else None
        self.legacy_posture = adapter.platform_debug_posture if self.edge is None else None
        self.impact = impact
        self.invalidate = invalidate
        self.clock = clock
        self.approval_ttl = approval_ttl
        self.drain_timeout = drain_timeout

    def _approval(self, approval: ManagedAdoptionApproval, controller: str) -> dict[str, Any]:
        if (
            type(approval) is not ManagedAdoptionApproval or type(controller) is not str
            or not controller or len(controller) > 128 or controller != approval.controller
            or type(approval.transaction_id) is not str
            or re.fullmatch(r"[0-9a-f]{24}", approval.transaction_id) is None
        ):
            raise _refusal("AUTHORITY", "An exact local controller approval is required")
        self._check_window(approval)
        source, legacy, peers = approval.source, approval.legacy, approval.peers
        if (
            type(source) is not WorkerBeeRuntimeSelection or type(legacy) is not LegacyDebugObservation
            or type(peers) is not AdoptionPeerPins
            or source != decode_runtime_selection(source.public_dict())
            or source.backend != "platform_debug" or source.generation != 1
            or source.config_path.startswith(EDGE_CONFIG_PREFIX)
            or legacy.selection_fingerprint != source.fingerprint
            or legacy.identity.backend != source.backend or legacy.identity.generation != source.generation
            or peers.oss.identity.backend != "oss"
            or peers.platform_debug.identity.backend != source.backend
            or peers.platform_debug.identity.generation != source.generation + 1
            or peers.oss.endpoint == peers.platform_debug.endpoint
            or peers.oss.server_sha256 == peers.platform_debug.server_sha256
            or legacy.identity.model_dump(exclude={"generation", "route_sha256"})
                != peers.platform_debug.identity.model_dump(exclude={"generation", "route_sha256"})
        ):
            raise _refusal("IDENTITY", "The reviewed legacy row and managed Debug owner do not match")
        return {
            "api_version": ADOPTION_KIND, "transaction_id": approval.transaction_id,
            "target": "platform_debug", "source": source.public_dict(),
            "legacy_owner": legacy.model_dump(), "peer_pins": peers.model_dump(),
            "created_at": approval.issued_at, "expires_at": approval.expires_at,
        }

    def _check_window(self, approval: ManagedAdoptionApproval) -> None:
        if (
            not all(type(t) in (int, float) and math.isfinite(t)
                    for t in (approval.issued_at, approval.expires_at))
            or not 0 <= approval.issued_at <= self.clock() < approval.expires_at
            or approval.expires_at - approval.issued_at > self.approval_ttl
        ):
            raise _refusal("APPROVAL_EXPIRED", "Adoption approval is outside its validity window")

    def _verify_legacy(self, observed: LegacyDebugObservation, record: Mapping[str, Any]) -> None:
        if type(observed) is not LegacyDebugObservation or observed.model_dump() != record["legacy_owner"]:
            raise _refusal("OWNER_DRIFT", "Independent legacy route or physical owner readback changed")
        if self.legacy_posture and observed.identity.posture != self.legacy_posture:
            raise _refusal("OWNER_DRIFT", "Observed Debug posture differs from the configured legacy posture")

    def _require_drained(self, transaction_id: str) -> None:
        if not self.cutover.drain(transaction_id, timeout=self.drain_timeout):
            raise _refusal("NOT_DRAINED", "Adoption admission stays closed until exact work drains")
        impact = self.impact()
        if impact.get("active_controlled_runs") or impact.get("mutation_count"):
            raise _refusal("NOT_DRAINED", "Adoption has outstanding controlled runs or mutations")

    @staticmethod
    def _require_record(live: dict[str, Any], expected: dict[str, Any], phases: set[str]) -> str:
        phase = live["phase"]
        if phase not in phases or live != {**expected, "phase": phase}:
            raise _refusal("FENCED", "Adoption phase or exact reviewed approval changed")
        return phase

    def prepare(
        self, approval: ManagedAdoptionApproval, *, controller: str, legacy_owner: LegacyOwnerFence,
    ) -> dict[str, Any]:
        """Close the legacy owner, drain and record readiness for explicit mode handoff."""
        if self.edge is not None:
            raise _refusal("MODE", "Adoption preparation requires the legacy controller")
        record = self._approval(approval, controller)
        transaction_id = approval.transaction_id
        with self.cutover.controller():
            posture = self.cutover.posture()
            if posture["transaction_id"] == transaction_id:
                live = self.cutover.journal(transaction_id, controller=controller)
                phase = self._require_record(live, record, _PREPUBLISH)
            else:
                with legacy_owner() as observed:
                    self._verify_legacy(observed, record)
                    self._check_window(approval)
                    self.cutover.claim_adoption(transaction_id, controller, approval.source, record)
                phase = "adoption_draining"
            self._require_drained(transaction_id)
            with legacy_owner() as observed:
                self._verify_legacy(observed, record)
                self._check_window(approval)
                self.cutover.advance(
                    transaction_id, phase, "adoption_prepared", record, expected_selection=approval.source,
                )
            return self.cutover.journal(transaction_id, controller=controller)

    def _require_pins(self, expected: AdoptionPeerPins) -> ManagedEdgeAdapter:
        edge = self.edge
        if edge is None:
            raise _refusal("MODE", "Adoption publication requires the managed controller")
        if expected != AdoptionPeerPins(
            oss=AdoptionPeerPin.from_peer(edge.config.oss),
            platform_debug=AdoptionPeerPin.from_peer(edge.config.platform_debug),
        ):
            raise _refusal("PEER_PINS", "The managed peer configuration differs from the reviewed pins")
        return edge

    def publish(
        self, approval: ManagedAdoptionApproval, *, controller: str, legacy_owner: LegacyOwnerFence,
    ) -> dict[str, Any]:
        """Resume the exact prepared approval in managed mode and publish only once."""
        record = self._approval(approval, controller)
        transaction_id = approval.transaction_id
        edge = self._require_pins(approval.peers)
        with self.cutover.controller():
            live = self.cutover.journal(transaction_id, controller=controller)
            phase = self._require_record(live, record, {"adoption_prepared"})
            self._require_drained(transaction_id)
            with legacy_owner() as observed:
                self._verify_legacy(observed, record)
                edge.verify_selection("oss", approval.peers.oss.identity.generation)
                generation = approval.source.generation + 1
                runtime, qualification, managed = edge.verify_selection("platform_debug", generation)
                if managed.identity != approval.peers.platform_debug.identity:
                    raise _refusal("OWNER_DRIFT", "Managed Debug readback differs from the reviewed owner")
                self._check_window(approval)
                selected = make_runtime_selection(
                    runtime, reason="managed_adoption", generation=generation, clock=self.clock,
                )
                record.update(after=selected.public_dict(), target_qualification=qualification)
                self.cutover.advance(
                    transaction_id, phase, "adoption_published", record, publish=selected,
                    transport_identity=approval.peers.platform_debug.server_sha256,
                    expected_selection=approval.source,
                    validate_publication=lambda: self._check_window(approval),
                )
            published = self.cutover.journal(transaction_id, controller=controller)
            self._finalize_or_hold(published)
            return self.cutover.journal(transaction_id, controller=controller)

    def cancel(
        self, transaction_id: str, *, controller: str, legacy_owner: LegacyOwnerFence,
    ) -> dict[str, Any]:
        """Explicit legacy-only cancel, even if the original approval expired."""
        if self.edge is not None:
            raise _refusal("MODE", "Adoption cancellation requires the legacy controller")
        with self.cutover.controller():
            record = self.cutover.journal(transaction_id, controller=controller)
            phase = record.pop("phase")
            if record.get("api_version") != ADOPTION_KIND or phase not in _PREPUBLISH:
                raise _refusal("FENCED", "Adoption cannot be cancelled after publication")
            self._require_drained(transaction_id)
            with legacy_owner() as observed:
                self._verify_legacy(observed, record)
                self.cutover.advance(
                    transaction_id, phase, "adoption_canceled", record, reopen=True,
                    expected_selection=decode_runtime_selection(record["source"]),
                )
            return self.cutover.journal(transaction_id, controller=controller)

    def verify_published(self, record: dict[str, Any]) -> WorkerBeeRuntimeSelection:
        """Read back the exact adoption pins, including after a clean managed restart."""
        pins = AdoptionPeerPins.model_validate(record["peer_pins"])
        edge = self._require_pins(pins)
        selected = decode_runtime_selection(record["after"])
        expected_marker = {
            "transaction_id": record["transaction_id"], "generation": selected.generation,
            "transport_identity_sha256": pins.platform_debug.server_sha256,
        }
        if (
            selected.backend != "platform_debug" or selected.generation != 2
            or self.cutover.selected() != selected or self.cutover.publication() != expected_marker
        ):
            raise _refusal("FENCED", "Published adoption selection or receipt changed")
        runtime, qualification, observed = edge.verify_selection("platform_debug", selected.generation)
        if (
            runtime_fingerprint(runtime) != selected.fingerprint
            or qualification != record["target_qualification"]
            or observed.identity != pins.platform_debug.identity
        ):
            raise _refusal("OWNER_DRIFT", "Fresh managed Debug readback differs from publication")
        return selected

    def _finalize_or_hold(self, record: dict[str, Any]) -> None:
        transaction_id = record["transaction_id"]
        try:
            selected = self.verify_published(record)
            self.invalidate()
            self.cutover.advance(
                transaction_id, "adoption_published", "adoption_verified", record, reopen=True,
                expected_selection=selected,
            )
        except Exception:
            self.cutover.advance(
                transaction_id, "adoption_published", "adoption_published", record,
                hold="adoption_readback_required",
            )
            raise _refusal("READBACK_REQUIRED", "Published adoption needs exact managed readback") from None

    def recover_startup(self, record: dict[str, Any], posture: Mapping[str, Any]) -> None:
        """Never auto-publish. Only an already-published exact selection can be finalized."""
        if (
            record["phase"] != "adoption_published" or posture["admitted"]
            or posture["admission"] not in {"draining", "recovery_required"}
            or (posture["admission"] == "recovery_required" and posture["reason"] != "adoption_readback_required")
        ):
            return
        with self.cutover.controller():
            try:
                self._finalize_or_hold(record)
            except WorkerBeeCutoverError:
                # Startup remains available for bounded local status while admission is held.
                return
