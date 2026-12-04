"""Normalize reviewer findings for the ReviewBench matcher."""


def agent_name(tier, model):
    return f"assay-{tier}-{model}"


def candidate_findings(findings, agent):
    return [
        {
            "file": finding["path"],
            "start_line": finding["line"],
            "end_line": finding.get("end_line") or finding["line"],
            "message": finding["title"] + ". " + finding["message"],
            "producer": agent,
        }
        for finding in findings
    ]
