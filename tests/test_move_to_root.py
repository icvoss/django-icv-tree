"""Tests for the public compute_path() and move_to_root() services (#56).

move_to_root() is the root-level counterpart of move_to(); the pre_save
handler delegates a save-driven move to root to it, so these tests cover
both the direct call and the ``node.parent = None; node.save()`` path.
"""

from __future__ import annotations

import pytest

from icv_tree.exceptions import TreeStructureError
from icv_tree.services import check_tree_integrity, compute_path, move_to_root


class TestComputePath:
    def test_root_path(self):
        assert compute_path(None, 0) == "0001"
        assert compute_path(None, 2) == "0003"

    def test_child_path(self):
        assert compute_path("0001", 2) == "0001/0003"

    def test_overrides(self):
        assert compute_path("01", 0, separator=".", step_length=2) == "01.01"

    def test_reads_settings(self, settings):
        settings.ICV_TREE_STEP_LENGTH = 6
        assert compute_path(None, 0) == "000001"


def _capture_moves(mocker):
    from icv_tree.signals import node_moved

    mocker.patch(
        "icv_tree.services.mutations.transaction.on_commit",
        side_effect=lambda fn: fn(),
    )
    received: list[dict] = []

    def handler(sender, **kwargs):  # type: ignore[no-untyped-def]
        received.append({"sender": sender, **kwargs})

    node_moved.connect(handler, weak=False)
    return received, lambda: node_moved.disconnect(handler)


@pytest.mark.django_db
class TestMoveToRoot:
    def test_moves_subtree_to_last_root(self, tree_nodes, simple_tree_model):
        child1 = tree_nodes["child1"]
        move_to_root(child1)

        child1.refresh_from_db()
        assert child1.parent_id is None
        assert child1.depth == 0
        assert child1.order == 2  # after root1 and root2
        assert child1.path == "0003"

        for name in ("grandchild1", "grandchild2"):
            node = tree_nodes[name]
            node.refresh_from_db()
            assert node.path.startswith("0003/")
            assert node.depth == 1

        assert check_tree_integrity(simple_tree_model)["total_issues"] == 0

    def test_closes_gap_among_old_siblings(self, tree_nodes):
        move_to_root(tree_nodes["child1"])
        child2 = tree_nodes["child2"]
        child2.refresh_from_db()
        assert child2.order == 0

    def test_updates_in_memory_node(self, tree_nodes):
        child1 = tree_nodes["child1"]
        move_to_root(child1)
        assert (child1.parent_id, child1.depth, child1.order, child1.path) == (None, 0, 2, "0003")

    def test_root_is_noop(self, tree_nodes, mocker):
        received, disconnect = _capture_moves(mocker)
        try:
            root1 = tree_nodes["root1"]
            move_to_root(root1)
        finally:
            disconnect()
        root1.refresh_from_db()
        assert root1.path == "0001"
        assert received == []

    def test_unsaved_node_raises(self, simple_tree_model):
        with pytest.raises(TreeStructureError):
            move_to_root(simple_tree_model(name="unsaved"))

    def test_emits_node_moved(self, tree_nodes, mocker):
        received, disconnect = _capture_moves(mocker)
        try:
            move_to_root(tree_nodes["child1"])
        finally:
            disconnect()
        assert len(received) == 1
        event = received[0]
        assert event["instance"].pk == tree_nodes["child1"].pk
        assert event["old_parent"].pk == tree_nodes["root1"].pk
        assert event["new_parent"] is None
        assert event["old_path"] == "0001/0001"

    def test_save_driven_move_delegates(self, tree_nodes, simple_tree_model, mocker):
        received, disconnect = _capture_moves(mocker)
        try:
            child1 = tree_nodes["child1"]
            child1.parent = None
            child1.save()
        finally:
            disconnect()
        child1.refresh_from_db()
        assert child1.path == "0003"
        assert len(received) == 1
        assert check_tree_integrity(simple_tree_model)["total_issues"] == 0


@pytest.mark.django_db
class TestMoveToRootScoped:
    def _build(self, scope):
        from tree_testapp.models import ScopedTree

        root = ScopedTree.objects.create(name="root", scope=scope)
        child = ScopedTree.objects.create(name="child", scope=scope, parent=root)
        grandchild = ScopedTree.objects.create(name="grandchild", scope=scope, parent=child)
        return root, child, grandchild

    def test_other_scope_untouched(self, db):
        from tree_testapp.models import Scope

        a = Scope.objects.create(name="A")
        b = Scope.objects.create(name="B")
        _, a_child, a_grand = self._build(a)
        _, b_child, b_grand = self._build(b)

        a_child.parent = None
        a_child.save()

        a_child.refresh_from_db()
        a_grand.refresh_from_db()
        b_child.refresh_from_db()
        b_grand.refresh_from_db()
        assert a_child.path == "0002"
        assert a_grand.path == "0002/0001"
        # Scope B shares the path prefix 0001/0001 but is a different tree:
        # the save-driven move used to rewrite its descendants too.
        assert b_child.path == "0001/0001"
        assert b_grand.path == "0001/0001/0001"
        assert b_grand.depth == 2

    def test_appends_after_own_scope_roots_only(self, db):
        from tree_testapp.models import Scope, ScopedTree

        a = Scope.objects.create(name="A")
        b = Scope.objects.create(name="B")
        _, a_child, _ = self._build(a)
        ScopedTree.objects.create(name="b1", scope=b)
        ScopedTree.objects.create(name="b2", scope=b)
        ScopedTree.objects.create(name="b3", scope=b)

        move_to_root(a_child)
        a_child.refresh_from_db()
        assert a_child.order == 1
        assert a_child.path == "0002"


@pytest.mark.django_db
class TestMoveToRootMTI:
    def test_moves_across_subtypes(self, db):
        from tree_testapp.models import Page, RedirectPage, RegularPage

        root = RegularPage.objects.create(name="root")
        mid = RedirectPage.objects.create(name="mid", parent=root, target_url="/x")
        leaf = RegularPage.objects.create(name="leaf", parent=mid)
        RegularPage.objects.create(name="other-root")

        move_to_root(mid)

        mid.refresh_from_db()
        leaf.refresh_from_db()
        assert mid.parent_id is None
        assert mid.path == "0003"
        assert leaf.path == "0003/0001"
        assert check_tree_integrity(Page)["total_issues"] == 0


@pytest.mark.django_db
class TestReorderNoneScope:
    def test_none_scope_value_matches_null(self, simple_tree_model):
        """A None value in scope_filter means IS NULL, not "= NULL" (no rows)."""
        from icv_tree.services.mutations import _reorder_siblings_after_removal

        r1 = simple_tree_model.objects.create(name="r1")
        r2 = simple_tree_model.objects.create(name="r2")
        r3 = simple_tree_model.objects.create(name="r3")
        simple_tree_model.objects.filter(pk=r1.pk).delete()  # handler reorders already
        simple_tree_model.objects.filter(pk__in=[r2.pk, r3.pk]).update(order=5)

        updated = _reorder_siblings_after_removal(simple_tree_model, None, 0, {"parent_id": None})
        assert updated == 2
