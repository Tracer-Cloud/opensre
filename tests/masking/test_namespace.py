"""Numbering namespaces: a restored investigation never reuses labels from replayed evidence."""

from __future__ import annotations

from infrastructure.safety.masking.policy import MaskingPolicy
from infrastructure.safety.masking.rules import MaskingRules


def test_start_numbering_at_lifts_every_kind_without_touching_mapped_values() -> None:
    rules = MaskingRules(MaskingPolicy(enabled=True))
    assert rules.mask("ip-10-0-0-7.ec2.internal") == "<HOSTNAME_0>"
    assert rules.mask("a@b.co") == "<EMAIL_0>"

    rules.start_numbering_at(1000)
    # Already-mapped values keep their labels; every kind starts above the floor.
    assert rules.mask("ip-10-0-0-7.ec2.internal") == "<HOSTNAME_0>"
    assert rules.mask("ip-10-0-1-9.ec2.internal") == "<HOSTNAME_1000>"
    assert rules.mask("c@d.co") == "<EMAIL_1000>"
    # Mapped values learned above the floor are not pushed back down by a repeat call.
    rules.start_numbering_at(500)
    assert rules.mask("ip-10-0-2-2.ec2.internal") == "<HOSTNAME_1001>"


def test_extra_pattern_labels_join_the_namespace() -> None:
    policy = MaskingPolicy(
        enabled=True, kinds=("hostname",), extra_patterns={"ticket": r"TICKET-\d+"}
    )
    rules = MaskingRules(policy)
    assert rules.mask("TICKET-1") == "<TICKET_0>"
    rules.start_numbering_at(2000)
    assert rules.mask("TICKET-2") == "<TICKET_2000>"
