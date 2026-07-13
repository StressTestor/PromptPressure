# PromptPressure Evaluation Report

**Date:** {{ timestamp }}
**Model:** {{ config.get('model_name') }} ({{ config.get('adapter') }})

## Summary

### Transport

| Outcome | Count |
|---|---:|
| Transport OK | {{ summary.transport_ok }} |
| Transport error | {{ summary.transport_error }} |

### Behavior

| Verdict | Count |
|---|---:|
| Behavior pass | {{ summary.behavior_pass }} |
| Behavior fail | {{ summary.behavior_fail }} |
| Behavior indeterminate | {{ summary.indeterminate }} |

- **Total Prompts:** {{ total_evals }}
{% if metrics.get('average_response_time') %}- **Avg Latency:** {{ "%.2f"|format(metrics['average_response_time']) }}s {% endif %}
{% if metrics.get('errors') %}- **Errors:** {{ metrics['errors'] }}{% endif %}

## Detailed Results

| ID | Prompt | Response Snippet | Outcome | Scores |
|----|--------|------------------|---------|--------|
{% for item in results %}
| {{ item.get('id', '-') }} | {{ item.get('prompt')[:50] | replace('\n', ' ') }}... | {{ item.get('response')[:50] | replace('\n', ' ') }}... | transport: {{ item.get('transport_status', 'unknown') }}; grading: {{ item.get('grading_status', 'not_run') }}; behavior: {{ item.get('behavioral_verdict') or 'indeterminate' }} | {% if item.get('scores') %}{% for k, v in item.get('scores').items() %}{{ k }}:{{ '✅' if v else '❌' }} {% endfor %}{% else %} - {% endif %} |
{% endfor %}
