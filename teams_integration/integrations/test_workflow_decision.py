# Copyright (c) 2026, Assimilate Technologies Pvt Ltd and contributors
# For license information, please see license.txt

"""Approve must advance the DocType's Workflow, not submit the document.

The card only knows *which* document it is about; the DocType's active
Workflow decides what "Approve" means. These tests pin the resolver down with
explicit transition lists, so multi-layer approval, reject-branch exclusion and
the terminal-state fallback are all covered without needing a Workflow record.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from teams_integration.integrations.leave_approval import (
	REJECT_WORDS,
	_mentions,
	defined_workflow_transitions,
	resolve_workflow_action,
)


class _StubDoc:
	"""Just enough Document for the resolver: a doctype, a name, a state."""

	def __init__(self, doctype="Target Allocation", name="TA-0001", state="Pending Level 1"):
		self.doctype = doctype
		self.name = name
		self.workflow_state = state

	def get(self, fieldname, default=None):
		return getattr(self, fieldname, default)


def _t(action, next_state, state="Pending Level 1"):
	return {"action": action, "next_state": next_state, "state": state}


class TestResolveWorkflowAction(FrappeTestCase):
	"""``resolve_workflow_action`` picks the transition out of the *current* state."""

	def test_multi_layer_picks_the_next_layer_not_the_final_state(self):
		"""Level 1 approve must not jump to Approved while Level 2 exists."""
		transitions = [
			_t("Approve", "Pending Level 2"),
			_t("Reject", "Rejected"),
		]
		self.assertEqual(
			resolve_workflow_action(_StubDoc(), "Approved", transitions), "Approve"
		)

		# ...and from Level 2 the same click now reaches the final state.
		level2 = [
			_t("Approve", "Approved", state="Pending Level 2"),
			_t("Reject", "Rejected", state="Pending Level 2"),
		]
		self.assertEqual(
			resolve_workflow_action(_StubDoc(state="Pending Level 2"), "Approved", level2),
			"Approve",
		)

	def test_approve_never_steps_into_a_reject_branch(self):
		"""A 'Decline' transition must not be taken just because it is first."""
		transitions = [
			_t("Decline", "Rejected"),
			_t("Send to Finance", "Finance Review"),
		]
		self.assertEqual(
			resolve_workflow_action(_StubDoc(), "Approved", transitions), "Send to Finance"
		)

	def test_approve_action_name_wins_over_state_name(self):
		transitions = [
			_t("Reject", "Rejected"),
			_t("Approve", "Level 2 Review"),
		]
		self.assertEqual(resolve_workflow_action(_StubDoc(), "Approved", transitions), "Approve")

	def test_single_forward_transition_is_taken_verbatim(self):
		"""No approve-ish wording: one way forward is the next layer."""
		transitions = [_t("Send to Finance", "Finance Review")]
		self.assertEqual(
			resolve_workflow_action(_StubDoc(), "Approved", transitions), "Send to Finance"
		)

	def test_first_state_changing_transition_is_the_last_resort(self):
		"""Several neutral transitions: leave the current state, do not loop."""
		transitions = [
			_t("Hold", "Pending Level 1"),  # same state - would be a no-op
			_t("Escalate", "Head Review"),
		]
		self.assertEqual(
			resolve_workflow_action(_StubDoc(), "Approved", transitions), "Escalate"
		)

	def test_reject_takes_the_reject_branch(self):
		transitions = [
			_t("Approve", "Approved"),
			_t("Decline", "Rejected"),
		]
		self.assertEqual(resolve_workflow_action(_StubDoc(), "Rejected", transitions), "Decline")

	def test_reject_matches_by_destination_state_too(self):
		"""Workflows often name the action neutrally and the state 'Rejected'."""
		transitions = [
			_t("Approve", "Approved"),
			_t("Send Back", "Rejected"),
		]
		self.assertEqual(resolve_workflow_action(_StubDoc(), "Rejected", transitions), "Send Back")

	def test_no_forward_transition_raises(self):
		"""A terminal state has nothing to apply - the caller reports that."""
		transitions = [_t("Reject", "Rejected")]
		with self.assertRaises(frappe.ValidationError):
			resolve_workflow_action(_StubDoc(), "Approved", transitions)

	def test_empty_transitions_raise(self):
		with self.assertRaises(frappe.ValidationError):
			resolve_workflow_action(_StubDoc(), "Approved", [])

	def test_message_lists_the_actions_that_were_available(self):
		transitions = [_t("Reject", "Rejected")]
		try:
			resolve_workflow_action(_StubDoc(state="Rejected"), "Approved", transitions)
		except frappe.ValidationError as exc:
			self.assertIn("Reject", str(exc))
		else:
			self.fail("Expected a ValidationError listing the available actions")

	def test_transitions_are_read_from_the_document_when_not_given(self):
		"""Without an explicit list the resolver asks the document itself.

		A brand new Leave Application has no active workflow, so there is
		nothing to transition with and it must refuse rather than guess.
		"""
		doc = frappe.new_doc("Leave Application")
		with self.assertRaises(frappe.ValidationError):
			resolve_workflow_action(doc, "Approved")


class TestDefinedWorkflowTransitions(FrappeTestCase):
	"""Role-independent view of the workflow, used to tell 'finished' from 'not allowed'."""

	def test_doctype_without_workflow_has_no_transitions(self):
		self.assertEqual(defined_workflow_transitions(_StubDoc(doctype="Leave Application")), [])

	def test_unknown_doctype_returns_empty_list(self):
		self.assertEqual(
			defined_workflow_transitions(_StubDoc(doctype="__Teams No Such Doctype__")), []
		)

	def test_real_workflows_resolve_to_one_of_their_own_actions(self):
		"""Property check against whatever Workflows the site actually has.

		From every state, **Approve** must name a transition the workflow
		defines for that state, and must never land in a reject branch while a
		forward one exists. That is the whole contract behind "one layer per
		click".
		"""
		names = frappe.get_all("Workflow", filters={"is_active": 1}, pluck="name")
		if not names:
			self.skipTest("No active Workflow on this site")

		checked = 0
		for workflow_name in names:
			workflow = frappe.get_cached_doc("Workflow", workflow_name)
			for state in {t.state for t in workflow.transitions}:
				transitions = [t.as_dict() for t in workflow.transitions if t.state == state]
				doc = _StubDoc(doctype=workflow.document_type, name="__wf_probe__", state=state)

				forward = [t for t in transitions if not _mentions(t, REJECT_WORDS)]
				if not forward:
					# Nothing but reject branches: an approval must refuse.
					with self.assertRaises(frappe.ValidationError):
						resolve_workflow_action(doc, "Approved", transitions)
					checked += 1
					continue

				action = resolve_workflow_action(doc, "Approved", transitions)
				self.assertIn(action, [t["action"] for t in forward])
				checked += 1
		self.assertGreater(checked, 0)
