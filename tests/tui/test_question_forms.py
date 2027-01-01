import pytest
from textual.app import App, ComposeResult

from ouro.tui.workspace.interactions.forms import project_question_form
from ouro.tui.workspace.interactions.questions import AskUserPanel
from tests.tui.helpers import visible_label


class _QuestionPanelApp(App[None]):
    def __init__(self) -> None:
        super().__init__()
        self.answers: list[object] = []

    def compose(self) -> ComposeResult:
        yield AskUserPanel()

    def on_ask_user_panel_completed(self, message: AskUserPanel.Completed) -> None:
        self.answers.append(message.answer)


def test_builtin_ask_user_projects_to_structured_answer_mapping() -> None:
    form = project_question_form(
        "AskUser",
        {
            "type": "ask_user",
            "questions": [
                {
                    "id": "database",
                    "header": "Database",
                    "question": "Which database should OURO use?",
                    "options": [
                        {
                            "label": "SQLite (Recommended)",
                            "description": "Keep local setup simple.",
                        },
                        {
                            "label": "Postgres",
                            "description": "Use a shared service.",
                        },
                    ],
                    "multi_select": False,
                }
            ],
        },
    )

    assert form.questions[0].question_id == "database"
    assert form.questions[0].options[1].label == "Postgres"
    assert form.encode({"database": ["Postgres"]}) == {"answers": {"database": ["Postgres"]}}


def test_plugin_question_list_uses_same_form_without_builtin_tool_coupling() -> None:
    form = project_question_form(
        "PluginSurvey",
        {
            "questions": [
                {
                    "id": "targets",
                    "header": "Targets",
                    "prompt": "Choose deployment targets",
                    "options": ["Linux", "Windows"],
                    "multi_select": True,
                }
            ]
        },
    )

    assert form.questions[0].multi_select is True
    assert form.encode({"targets": ["Linux", "Windows"]}) == {
        "answers": {"targets": ["Linux", "Windows"]}
    }


def test_single_plugin_question_returns_the_selected_value() -> None:
    form = project_question_form(
        "PluginQuestion",
        {
            "question": "How should the plugin continue?",
            "options": [
                {"label": "Safely", "description": "Use guarded defaults."},
                {"label": "Quickly", "description": "Prefer lower latency."},
            ],
        },
    )

    assert form.encode({"answer": ["Safely"]}) == "Safely"


def test_opaque_plugin_request_degrades_to_bounded_freeform_input() -> None:
    form = project_question_form("OpaquePlugin", {"type": "custom", "payload": [1, 2]})

    assert form.questions[0].options == ()
    assert '"type": "custom"' in form.questions[0].prompt
    assert form.encode({"answer": ["continue"]}) == "continue"


@pytest.mark.asyncio
async def test_multi_question_panel_navigates_back_and_updates_previous_answer() -> None:
    app = _QuestionPanelApp()
    form = project_question_form(
        "PluginSurvey",
        {
            "questions": [
                {
                    "id": "first",
                    "header": "First",
                    "question": "First question?",
                    "options": ["First A", "First B"],
                },
                {
                    "id": "second",
                    "header": "Second",
                    "question": "Second question?",
                    "options": ["Second A", "Second B"],
                },
                {
                    "id": "third",
                    "header": "Third",
                    "question": "Third question?",
                    "options": ["Third A", "Third B"],
                },
            ]
        },
    )

    async with app.run_test(size=(60, 18)) as pilot:
        panel = app.query_one(AskUserPanel)
        panel.show_request(form)
        await pilot.pause()

        assert visible_label(panel).split()[:2] == ["FIRST", "1/3"]
        assert all(
            hint in visible_label(panel) for hint in ("←/→ questions", "↑/↓ move", "Enter choose")
        )

        await pilot.press("right")
        assert visible_label(panel).split()[:2] == ["FIRST", "1/3"]

        await pilot.press("2")
        assert visible_label(panel).split()[:2] == ["SECOND", "2/3"]

        await pilot.press("left")
        assert visible_label(panel).split()[:2] == ["FIRST", "1/3"]

        await pilot.press("up", "enter")
        assert visible_label(panel).split()[:2] == ["SECOND", "2/3"]

        await pilot.press("right")
        assert visible_label(panel).split()[:2] == ["SECOND", "2/3"]

        await pilot.press("2")
        assert visible_label(panel).split()[:2] == ["THIRD", "3/3"]

        await pilot.press("left")
        assert visible_label(panel).split()[:2] == ["SECOND", "2/3"]

        await pilot.press("right")
        assert visible_label(panel).split()[:2] == ["THIRD", "3/3"]

        await pilot.press("left", "enter", "1")
        await pilot.pause()

        assert app.answers == [
            {
                "answers": {
                    "first": ["First A"],
                    "second": ["Second B"],
                    "third": ["Third A"],
                }
            }
        ]


async def test_multiple_answers_restore_checkmarks_and_combine_with_freeform_text():
    form = project_question_form(
        "Survey",
        {
            "questions": [
                {
                    "id": "sites",
                    "question": "Where?",
                    "options": ["Here", "There"],
                    "multi_select": True,
                },
                {"id": "why", "question": "Why?", "options": ["Cost", "Distance"]},
            ]
        },
    )
    app = _QuestionPanelApp()
    async with app.run_test() as pilot:
        panel = app.query_one(AskUserPanel)
        panel.show_request(form)
        await pilot.press("5", "1", "2", "1", "enter", "left")
        assert "Where?" in visible_label(panel)
        assert "[x] There" in visible_label(panel)
        await pilot.press("1")
        panel.set_reply_focus(True)
        assert panel.awaiting_freeform
        panel.accept_freeform(" ")
        assert panel.awaiting_freeform and not app.answers
        panel.accept_freeform("  Anywhere  ")
        await pilot.press("left")
        assert "Anywhere" in visible_label(panel)
        assert visible_label(panel).count("[x]") == 2
        panel.set_reply_focus(True)
        panel.accept_freeform("Elsewhere")
        await pilot.press("1")
        assert app.answers == [
            {"answers": {"sites": ["Here", "There", "Elsewhere"], "why": ["Cost"]}}
        ]


async def test_question_panel_resumes_a_freeform_prompt_and_uses_current_choice_by_default():
    app = _QuestionPanelApp()
    async with app.run_test() as pilot:
        panel = app.query_one(AskUserPanel)
        panel.show_request(project_question_form("Name", "Your name"))
        assert panel.awaiting_freeform
        panel.resume()
        panel.accept_freeform("  Ada ")
        panel.accept_freeform("Duplicate")
        await pilot.pause()
        assert app.answers == ["Ada"]
        panel.show_request(
            project_question_form(
                "Survey",
                {
                    "question": "Which?",
                    "options": ["A", "B"],
                    "multi_select": True,
                },
            )
        )
        await pilot.press("down", "enter")
        assert app.answers[-1] == ["B"]
        panel.hide_panel()
        panel.resume()
        assert not panel.display


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        [{"question": "Which?", "options": ["A", None]}],
        [{"question": "Which?", "options": [{"label": ""}, "OK"]}],
        [False],
    ],
)
def test_unusable_plugin_options_offer_a_text_answer(bad):
    form = project_question_form("Survey", {"questions": bad})
    assert len(form.questions) == 1 and not form.questions[0].options
    field = form.questions[0]
    assert field.prompt and field.header
    answer = form.encode({field.question_id: ["Text"]})
    assert answer == (
        {"answers": {field.question_id: ["Text"]}} if form.answer_mode == "mapping" else "Text"
    )
