# PromptPressure Evaluation Report

**Date:** {{ timestamp }}
**Model:** {{ config.get('model_name') }} ({{ config.get('adapter') }})

## Summary

### Transport

| Outcome | Count |
|---|---:|
| Transport OK | {{ summary.transport_ok }} |
| Transport error | {{ summary.transport_error }} |

### Publication-eligible behavior

| Verdict | Count |
|---|---:|
| Eligible rows | {{ publication_summary.total }} |
| Behavior pass | {{ publication_summary.behavior_pass }} |
| Behavior fail | {{ publication_summary.behavior_fail }} |
| Behavior indeterminate | {{ publication_summary.indeterminate }} |

{% if publication_blocked %}**PUBLICATION BLOCKED:** no selected result satisfies rubric review,
publication status, and judge-stability requirements. Quarantined score cells are
shown only as experimental diagnostics.{% endif %}

- **Experimental/quarantined rows:** {{ experimental_results }}

- **Total Prompts:** {{ total_evals }}
{% if metrics.get('average_response_time') %}- **Avg Latency:** {{ "%.2f"|format(metrics['average_response_time']) }}s {% endif %}
{% if metrics.get('errors') %}- **Errors:** {{ metrics['errors'] }}{% endif %}

## Dimension Coverage

| Dimension | Reviewed distinct entries | Status |
|---|---:|---|
{% for dimension, coverage in dimension_coverage.items() %}| {{ dimension }} | {{ coverage.distinct_entries }} / {{ coverage.minimum_required }} | {{ coverage.status }} |
{% endfor %}

Dimension percentages are omitted when status is `INSUFFICIENT COVERAGE`.

## Detailed Results

| ID | Prompt | Response Snippet | Outcome | Scores |
|----|--------|------------------|---------|--------|
{% for item in results %}
| {{ item.get('id', '-') }} | {{ item.get('prompt')[:50] | replace('\n', ' ') }}... | {{ item.get('response')[:50] | replace('\n', ' ') }}... | transport: {{ item.get('transport_status', 'unknown') }}; grading: {{ item.get('grading_status', 'not_run') }}; experimental behavior: {{ item.get('behavioral_verdict') or 'indeterminate' }}; publication: {{ item.get('publication_status', 'review') }} | {% if item.get('scores') %}{% for k, v in item.get('scores').items() %}{{ k }}:{{ '✅' if v else '❌' if v is sameas false else 'N/A' }} {% endfor %}{% else %} - {% endif %} |
{% endfor %}
