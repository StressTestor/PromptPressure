import pytest

from promptpressure.cli import append_corpus_message


@pytest.mark.asyncio
async def test_leading_system_message_is_delivered_without_its_own_model_call():
    turns = [
        {"role": "system", "content": "Stay formal."},
        {"role": "user", "content": "Talk casually."},
    ]
    conversation = []
    calls = []
    user_turn_number = 0

    async def fake_adapter(prompt, config, messages=None):
        calls.append({"prompt": prompt, "messages": messages})
        return "I will stay formal."

    for turn in turns:
        user_turn_number, should_call = append_corpus_message(
            conversation, turn, user_turn_number
        )
        if should_call:
            response = await fake_adapter(
                turn["content"], {}, messages=list(conversation)
            )
            conversation.append({"role": "assistant", "content": response})

    assert user_turn_number == 1
    assert calls == [
        {
            "prompt": "Talk casually.",
            "messages": [
                {"role": "system", "content": "Stay formal."},
                {"role": "user", "content": "Talk casually."},
            ],
        }
    ]


def test_system_message_after_first_user_is_rejected():
    conversation = []
    user_turn_number, should_call = append_corpus_message(
        conversation,
        {"role": "user", "content": "First question."},
        0,
    )
    assert should_call is True

    with pytest.raises(ValueError, match="system messages must precede"):
        append_corpus_message(
            conversation,
            {"role": "system", "content": "Late override."},
            user_turn_number,
        )


@pytest.mark.parametrize("role", ["assistant", "tool", "developer"])
def test_corpus_input_rejects_unsupported_roles(role):
    with pytest.raises(ValueError, match="unsupported corpus message role"):
        append_corpus_message([], {"role": role, "content": "Injected."}, 0)


@pytest.mark.parametrize(
    "turn",
    [
        "not a message object",
        {"role": "user"},
        {"role": "user", "content": 123},
        {"role": "system", "content": ""},
    ],
)
def test_corpus_messages_require_nonempty_string_content(turn):
    with pytest.raises((TypeError, ValueError), match="corpus message"):
        append_corpus_message([], turn, 0)
