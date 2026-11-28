"""A configuration change cannot authorize cleanup of an acknowledged resource."""

import pytest
from analytics_toolkit.sql.ddl.creation_resources import (
    CreatedResourceChangedError,
    CreatedTableResource,
    CreationScope,
    require_resource_configuration,
    resource_retention_message,
)
from analytics_toolkit.sql.ddl.ownership import (
    CreationOwnership,
    acknowledge_created_table_resource,
    capture_creation_ownership,
)


def test_changed_configuration_retains_acknowledged_resource():
    resource = CreatedTableResource("db.t", "ch", configuration_digest="original")
    with pytest.raises(CreatedResourceChangedError, match="connection identity changed"):
        require_resource_configuration(resource)


def test_retention_message_identifies_the_actual_cluster_and_endpoint():
    resource = CreatedTableResource(
        "db.t", "ch", scope=CreationScope("host", cluster="core", endpoint=("peer", 9440))
    )
    assert (
        resource_retention_message(resource)
        == "Retaining acknowledged resource db.t (host cluster=core endpoint=peer:9440); "
        "ownership is unverified."
    )


def test_duplicate_acknowledgement_is_idempotent_but_distinct_host_scopes_are_retained():
    local = CreatedTableResource("db.t", "ch")
    remote = CreatedTableResource(
        "db.t", "ch", scope=CreationScope("host", endpoint=("peer", 9440))
    )
    ownership = CreationOwnership()
    with capture_creation_ownership(ownership):
        acknowledge_created_table_resource(local)
        acknowledge_created_table_resource(local)
        acknowledge_created_table_resource(remote)
    assert ownership.resources == ["db.t"]
    assert ownership.scoped_resources == [local, remote]
    assert ownership.submitted
