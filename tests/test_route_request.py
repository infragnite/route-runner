import importlib.util
import json
import subprocess
import sys
import pathlib
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "route_request.py"
spec = importlib.util.spec_from_file_location("route_request", SCRIPT)
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "ci.yml"
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)

SELF = "${{ (github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name != github.repository) && 'ubuntu-latest' || fromJSON('[\"self-hosted\", \"rust-4c-8gb\"]') }}"


def run(jobs, outputs=None):
    return route.request({"jobs": jobs}, outputs or {})["classes"]


class RouteRequestTest(unittest.TestCase):
    def test_hosted_job_may_run_only_on_github(self):
        self.assertEqual(
            run({"ci": {"runs-on": "ubuntu-latest"}}),
            [{"key": "ci", "name": "ci", "default": ["ubuntu-latest"], "hosted": ["ubuntu-latest"], "needs": []}],
        )

    def test_self_hosted_job_may_run_on_its_labels_or_github(self):
        self.assertEqual(
            run({"lint": {"runs-on": SELF, "needs": "ci"}, "ci": {"runs-on": "ubuntu-latest"}})[0],
            {
                "key": "lint",
                "name": "lint",
                "default": ["self-hosted", "rust-4c-8gb"],
                "hosted": ["ubuntu-latest"],
                "self_allowed": [["self-hosted", "rust-4c-8gb"]],
                "needs": ["ci"],
            },
        )

    def test_unnamed_matrix_rows_take_the_matrix_keys_in_order(self):
        (c,) = run({"bazel": {"runs-on": SELF, "strategy": {"matrix": {"bazel": ["8.4.2", "9.3.1"], "os": ["x"]}}}})
        self.assertEqual(c["name"], "bazel")
        self.assertEqual(c["matrix_keys"], ["bazel", "os"])
        self.assertEqual(c["rows"], [{"bazel": "8.4.2", "os": "x"}, {"bazel": "9.3.1", "os": "x"}])

    def test_matrix_from_a_given_output(self):
        matrix = {"version": "${{ fromJson(needs.bins.outputs.matrix) }}", "target": ["jvm"]}
        job = {"name": "conformance (${{ matrix.version }}, ${{ matrix.target }})", "runs-on": SELF, "strategy": {"matrix": matrix}}
        (c,) = run({"conformance": job}, {"bins.matrix": ["2.4.0", "2.4.10"]})
        self.assertEqual(c["name"], "conformance")
        self.assertEqual(c["matrix_keys"], ["version", "target"])
        self.assertEqual(c["rows"], [{"version": "2.4.0", "target": "jvm"}, {"version": "2.4.10", "target": "jvm"}])

    def test_matrix_from_an_output_not_given_is_left_out(self):
        job = {"runs-on": SELF, "strategy": {"matrix": {"v": "${{ fromJson(needs.bins.outputs.matrix) }}"}}}
        self.assertEqual(run({"conformance": job}), [])

    def test_include_extends_matching_rows_and_adds_the_rest(self):
        matrix = {
            "kotlin": ["2.4.0", "2.4.10"],
            "gradle": ["9.7.0"],
            "include": [{"kotlin": "2.4.0", "ksp": True}, {"kotlin": "2.4.0", "gradle": "7.6.3", "ksp": False}],
        }
        (c,) = run({"gradle": {"runs-on": SELF, "strategy": {"matrix": matrix}}})
        self.assertEqual(c["matrix_keys"], ["kotlin", "gradle", "ksp"])
        self.assertEqual(
            c["rows"],
            [
                {"kotlin": "2.4.0", "gradle": "9.7.0", "ksp": True},
                {"kotlin": "2.4.10", "gradle": "9.7.0"},
                {"kotlin": "2.4.0", "gradle": "7.6.3", "ksp": False},
            ],
        )

    def test_exclude_drops_matching_rows(self):
        matrix = {"a": [1, 2], "b": ["x", "y"], "exclude": [{"a": 2, "b": "y"}]}
        (c,) = run({"j": {"runs-on": SELF, "strategy": {"matrix": matrix}}})
        self.assertEqual(c["rows"], [{"a": 1, "b": "x"}, {"a": 1, "b": "y"}, {"a": 2, "b": "x"}])

    def test_the_asking_job_is_not_placed(self):
        jobs = {"route": {"runs-on": "ubuntu-latest"}, "ci": {"runs-on": "ubuntu-latest"}}
        self.assertEqual([c["key"] for c in route.request({"jobs": jobs}, {}, "route")["classes"]], ["ci"])

    def test_a_job_reading_the_answer_needs_the_asking_job_and_is_placed(self):
        reads = "${{ fromJSON(needs.route.outputs.runs-on).lint || fromJSON('[\"self-hosted\", \"rust-4c-8gb\"]') }}"
        jobs = {
            "route": {"runs-on": "ubuntu-latest"},
            "lint": {"runs-on": reads, "needs": "route"},
            "gate": {"runs-on": SELF, "needs": ["route", "lint"]},
        }
        classes = route.request({"jobs": jobs}, {}, "route")["classes"]
        self.assertEqual(
            [(c["key"], c["default"], c["needs"]) for c in classes],
            [("lint", ["self-hosted", "rust-4c-8gb"], []), ("gate", ["self-hosted", "rust-4c-8gb"], ["lint"])],
        )

    def test_a_gating_job_asks_only_for_its_dependents(self):
        reads = "${{ fromJSON(needs.bins.outputs.runs-on).conf || fromJSON('[\"self-hosted\", \"rust-4c-8gb\"]') }}"
        jobs = {
            "route": {"runs-on": "ubuntu-latest"},
            "bins": {"runs-on": SELF, "needs": "route"},
            "plugin": {"runs-on": SELF, "needs": "route"},
            "conf": {"runs-on": reads, "needs": ["route", "bins"]},
            "gradle": {"runs-on": SELF, "needs": ["route", "bins", "plugin", "conf"]},
            "gate": {"runs-on": SELF, "if": "always()", "needs": ["conf", "gradle"]},
        }
        classes = route.request({"jobs": jobs}, {}, "bins", ["conf", "gradle"])["classes"]
        self.assertEqual(
            [(c["key"], c["needs"]) for c in classes],
            [("conf", []), ("gradle", ["conf"])],
        )

    def test_only_naming_no_such_job_fails(self):
        with self.assertRaises(SystemExit):
            route.request({"jobs": {"ci": {"runs-on": "ubuntu-latest"}}}, {}, "ci", ["nope"])

    def test_conditional_job_and_its_dependents_are_left_out(self):
        jobs = {
            "ci": {"runs-on": "ubuntu-latest"},
            "build-release": {"runs-on": "ubuntu-latest", "if": "github.ref == 'refs/heads/master'", "needs": ["ci"]},
            "release": {"runs-on": "ubuntu-latest", "needs": ["build-release"]},
            "gate": {"runs-on": SELF, "if": "always()", "needs": ["ci"]},
        }
        self.assertEqual([c["key"] for c in run(jobs)], ["ci", "gate"])

    def test_a_job_that_runs_when_its_needs_succeed_is_placed(self):
        jobs = {
            "bins": {"runs-on": SELF},
            "plugin": {"runs-on": SELF},
            "gradle": {
                "runs-on": SELF,
                "needs": ["bins", "plugin"],
                "if": "${{ !cancelled() && needs.bins.result == 'success' && needs.plugin.outputs.gradle_plugin == 'success' }}",
            },
            "tools": {"runs-on": SELF, "needs": ["bins"], "if": "${{ !cancelled() && needs.bins.result == 'success' }}"},
            "after": {"runs-on": SELF, "needs": ["bins"], "if": "success()"},
            "job": {"runs-on": SELF},
            "uses-job": {"runs-on": SELF, "needs": ["job"], "if": "${{ needs.job.result == 'success' }}"},
        }
        self.assertEqual([c["key"] for c in run(jobs)], ["bins", "plugin", "gradle", "tools", "after", "job", "uses-job"])

    def test_a_job_that_runs_only_when_the_run_fails_is_left_out(self):
        jobs = {
            "ci": {"runs-on": SELF},
            "alert": {"runs-on": SELF, "needs": ["ci"], "if": "failure()"},
            "report": {"runs-on": SELF, "needs": ["ci"], "if": "${{ contains(needs.*.result, 'failure') }}"},
            "undo": {"runs-on": SELF, "needs": ["ci"], "if": "${{ cancelled() }}"},
            "fix": {"runs-on": SELF, "needs": ["ci"], "if": "${{ needs.ci.result != 'success' }}"},
            "not-ok": {"runs-on": SELF, "needs": ["ci"], "if": "${{ !success() }}"},
            "shout": {"runs-on": SELF, "needs": ["ci"], "if": "${{ Failure() }}"},
        }
        self.assertEqual([c["key"] for c in run(jobs)], ["ci"])

    def test_a_job_conditioned_on_the_event_or_inputs_is_left_out(self):
        jobs = {
            "a": {"runs-on": SELF, "if": "github.event_name == 'push'"},
            "b": {"runs-on": SELF, "if": "${{ inputs.deploy && !cancelled() }}"},
            "c": {"runs-on": SELF, "if": "${{ vars.ENABLED == 'true' }}"},
            "d": {"runs-on": SELF, "if": "${{ github['ref'] == 'refs/heads/main' }}"},
            "e": {"runs-on": SELF, "if": "${{ GITHUB.event_name == 'push' }}"},
            "f": {"runs-on": SELF, "needs": ["a"], "if": "${{ !cancelled() && needs.a.outputs.changed == 'true' }}"},
            "g": {"runs-on": SELF, "needs": ["a"], "if": "${{ needs.a.outputs.changed }}"},
        }
        self.assertEqual(run(jobs), [])

    def test_non_scalar_matrix_and_unreadable_labels_are_left_out(self):
        jobs = {
            "release": {"runs-on": "${{ matrix.target.os }}", "strategy": {"matrix": {"target": [{"os": "ubuntu-latest"}]}}},
            "odd": {"runs-on": "${{ inputs.runner }}"},
        }
        self.assertEqual(run(jobs), [])

    def test_a_strategy_or_include_from_an_expression_is_left_out(self):
        jobs = {
            "s": {"runs-on": SELF, "strategy": "${{ fromJSON(needs.x.outputs.s) }}"},
            "i": {"runs-on": SELF, "strategy": {"matrix": {"v": ["1"], "include": "${{ fromJSON(needs.x.outputs.i) }}"}}},
            "n": {"runs-on": SELF, "name": 2026},
        }
        self.assertEqual([c["key"] for c in run(jobs)], ["n"])

    def test_matrix_name_with_other_text_is_left_out(self):
        job = {"name": "conf ${{ matrix.v }}", "runs-on": SELF, "strategy": {"matrix": {"v": ["1"]}}}
        self.assertEqual(run({"conf": job}), [])

    def test_the_command_line_reads_a_workflow_and_outputs(self):
        out = subprocess.run(
            [sys.executable, str(SCRIPT), str(FIXTURE), "--asking", "route", "--output", 'bins.matrix=["2.4.0", "2.4.10"]'],
            capture_output=True, text=True, check=True,
        )
        classes = json.loads(out.stdout)["classes"]
        self.assertEqual([c["key"] for c in classes], ["bins", "test", "gate"])
        self.assertEqual(classes[1]["rows"], [{"kotlin": "2.4.0"}, {"kotlin": "2.4.10"}])
        self.assertEqual(out.stderr, "route: release keeps its runs-on: runs only if github.ref == 'refs/heads/main'\n")


if __name__ == "__main__":
    unittest.main()
