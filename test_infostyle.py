import subprocess
from unittest.mock import Mock

import pytest

from digest_infostyle import InfostyleError, polish_digest

DRAFT = '• 🔬 Авторы показали прототип для Kubernetes. [Aenix](https://aenix.io/demo)'
EDITED = '• 🔬 Авторы показали, как работает прототип Kubernetes. [Aenix](https://aenix.io/demo)'
SOURCES = 'Context: Авторы показали прототип для Kubernetes.\nFull story: https://aenix.io/demo'


@pytest.fixture
def skill(tmp_path):
    for name in ('SKILL.md', 'references/composition.md', 'references/humanizer.md',
                 'references/reviewer.md', 'scripts/sanitize.py', 'scripts/slopcheck.py',
                 'scripts/rules.json'):
        f = tmp_path / name
        f.parent.mkdir(exist_ok=True)
        f.write_text('')
    (tmp_path / 'scripts/slopcheck.py').write_text(
        'print(\'{"passed": true, "measurements": {"removed": [], "added": []}}\')')
    return tmp_path


def test_approved_edit(skill):
    calls = []

    def ask(prompt, deadline):
        calls.append((prompt, deadline))
        return EDITED if len(calls) == 1 else 'ВЕРДИКТ: PASS\nБЛОКИРУЕТ\n- нет'

    assert polish_digest(DRAFT, SOURCES, ask, skill) == EDITED
    assert len(calls) == 2 and calls[0][1] == calls[1][1]
    assert SOURCES in calls[0][0] and SOURCES in calls[1][0]


@pytest.mark.parametrize('bad', [EDITED.replace('aenix.io', 'example.com'),
                                 EDITED.replace('🔬', '🆕'), 'Нет новостей',
                                 EDITED.replace('прототип', '7 версий прототипа')])
def test_rejects_changes_to_digest_contract(skill, bad):
    with pytest.raises(InfostyleError):
        polish_digest(DRAFT, SOURCES, lambda *_: bad, skill)


def test_rejects_moving_link_between_bullet_and_note(skill):
    link = '[Описание](https://example.org/details)'
    draft = f'{DRAFT}\n↳ Подробности: {link}'
    edited = f'{DRAFT} {link}\n↳ Подробности.'
    with pytest.raises(InfostyleError, match='links'):
        polish_digest(draft, SOURCES, lambda *_: edited, skill)


def test_retries_with_reviewer_feedback(skill, monkeypatch):
    monkeypatch.setattr('digest_infostyle.time.monotonic', lambda: 10)
    calls = []
    feedback = '- [строка 1] Не приписывай авторам релиз.'
    outputs = iter([EDITED, f'ВЕРДИКТ: FAIL\n{feedback}', EDITED, 'ВЕРДИКТ: PASS'])

    def ask(prompt, deadline):
        calls.append((prompt, deadline))
        return next(outputs)

    assert polish_digest(DRAFT, SOURCES, ask, skill) == EDITED
    assert feedback in calls[2][0]
    assert [deadline for _, deadline in calls] == [1810] * 4


BLOCKED = '• 🆕 Заявлен переход в 2027 году. [Источник](https://example.org/blocked)\n↳ Изменится срок.'
LAST = '• 🆕 Вышел новый инструмент. [Проект](https://example.org/tool)'
FULL = f'{DRAFT}\n\n{BLOCKED}\n{LAST}'
PARTIAL = f'{DRAFT}\n\n{LAST}'
FAIL_ITEM = 'ВЕРДИКТ: FAIL\nПУНКТЫ: 2\nИсточник не подтверждает срок.'


def test_omits_blocked_item_and_reviews_survivors(skill, capsys):
    seen = []
    outputs = iter([FULL, FAIL_ITEM, FULL, FAIL_ITEM, 'ВЕРДИКТ: PASS'])

    def ask(prompt, deadline):
        seen.append((prompt, deadline))
        return next(outputs)

    assert polish_digest(FULL, SOURCES, ask, skill) == PARTIAL
    assert len(seen) == 5 and len({deadline for _, deadline in seen}) == 1
    assert BLOCKED not in seen[-1][0]
    assert f'<черновик>\n{PARTIAL}\n</черновик>' in seen[-1][0]
    assert f'<редактура>\n{PARTIAL}\n</редактура>' in seen[-1][0]
    assert '[INFOSTYLE] partial approved; omitted items: 2' in capsys.readouterr().out


@pytest.mark.parametrize('blockers', ['', '2, 2', '4', '1, 2, 3', '2 или 3', '2\nПУНКТЫ: 3'])
def test_holds_when_no_valid_nonempty_subset(skill, blockers):
    verdict = f'ВЕРДИКТ: FAIL\nПУНКТЫ: {blockers}\nПричина.'
    outputs = iter([FULL, verdict, FULL, verdict])
    with pytest.raises(InfostyleError, match='review'):
        polish_digest(FULL, SOURCES, lambda *_: next(outputs), skill)


def test_partial_requires_fresh_lint(skill, monkeypatch):
    lint = Mock(side_effect=[FULL, FULL, InfostyleError('lint gate rejected the edit')])
    monkeypatch.setattr('digest_infostyle._lint', lint)
    ask = Mock(side_effect=[FULL, FAIL_ITEM, FULL, FAIL_ITEM])
    with pytest.raises(InfostyleError, match='partial held.*lint gate'):
        polish_digest(FULL, SOURCES, ask, skill)
    assert lint.call_count == 3
    assert lint.call_args.args[1:3] == (PARTIAL, PARTIAL)
    assert ask.call_count == 4


@pytest.mark.parametrize('final', [FAIL_ITEM, 'PASS', subprocess.TimeoutExpired('codex', 1)])
def test_partial_requires_final_pass(skill, final):
    outputs = iter([FULL, FAIL_ITEM, FULL, FAIL_ITEM, final])

    def ask(*_):
        result = next(outputs)
        if isinstance(result, Exception):
            raise result
        return result

    with pytest.raises(InfostyleError, match='partial|timeout'):
        polish_digest(FULL, SOURCES, ask, skill)


def test_final_refusal_has_single_line_reason(skill):
    outputs = iter([EDITED, 'ВЕРДИКТ: FAIL\nПервая причина',
                    EDITED, 'ВЕРДИКТ: FAIL\nПоследняя\x1b причина\nБез опоры'])
    with pytest.raises(InfostyleError, match='Последняя причина Без опоры') as exc:
        polish_digest(DRAFT, SOURCES, lambda *_: next(outputs), skill)
    assert 'Первая' not in str(exc.value)
    assert '\n' not in str(exc.value)


def test_codex_editor_uses_remaining_budget(monkeypatch):
    import core

    monkeypatch.setattr(core.time, 'monotonic', lambda: 10)
    monkeypatch.setattr(core, 'LLM_TIMEOUT', 240)
    monkeypatch.setattr(core.shutil, 'which', lambda *_a, **_kw: '/bin/codex')
    runner = Mock(return_value='Ответ')
    monkeypatch.setattr(core.VibeCore, '_run_codex', runner)
    editor = core.VibeCore.__new__(core.VibeCore)

    assert editor.ask_codex_editor('prompt', 1810) == 'Ответ'
    assert runner.call_args.args[-1] == 1800


def test_reviewer_rejects_both_attempts(skill):
    outputs = iter([EDITED, 'FAIL: изменился смысл', EDITED, 'FAIL: изменился смысл'])
    with pytest.raises(InfostyleError, match='review'):
        polish_digest(DRAFT, SOURCES, lambda *_: next(outputs), skill)


def test_missing_skill_and_timeout(skill):
    with pytest.raises(InfostyleError, match='assets'):
        polish_digest(DRAFT, SOURCES, lambda *_: pytest.fail('must not call LLM'), skill / 'missing')

    def timeout(*_args):
        raise subprocess.TimeoutExpired('codex', 1)

    with pytest.raises(InfostyleError, match='timeout'):
        polish_digest(DRAFT, SOURCES, timeout, skill)


@pytest.mark.parametrize('outcome', ['approved', 'partial', 'quiet', 'held'])
def test_main_publication_gate(monkeypatch, tmp_path, capsys, outcome, skill):
    import main

    core = Mock()
    core.ask_llm.return_value = main.NO_NEWS_MARKER if outcome == 'quiet' else DRAFT
    collectors = Mock()
    for name in dir(main.Collectors):
        if name.startswith('collect_'):
            getattr(collectors, name).return_value = ''
    collectors.collect_telegram.return_value = SOURCES
    collectors.candidates = []
    collectors.source_counts = {}
    dedup = Mock()
    dedup.stats.return_value = dict.fromkeys(
        ['checked', 'duplicates', 'passthrough', 'total_clusters', 'total_items', 'generic_anchors'], 0)
    dedup.event_signals.return_value = []
    polish = Mock(return_value=EDITED)
    if outcome == 'partial':
        core.ask_llm.return_value = FULL
        core.ask_codex_editor.side_effect = [FULL, FAIL_ITEM, FULL, FAIL_ITEM, 'ВЕРДИКТ: PASS']
        polish.side_effect = lambda draft, intelligence, ask: polish_digest(draft, intelligence, ask, skill)
    elif outcome == 'held':
        polish.side_effect = InfostyleError('review rejected the edit: Не указан автор')
    audit, pending, save = Mock(), Mock(), Mock()
    for name, value in {
        'VibeCore': lambda: core, 'Collectors': lambda *_a, **_kw: collectors,
        'EventDedup': lambda **_kw: dedup, 'polish_digest': polish,
        'WORKSPACE': str(tmp_path), 'SOURCE_HEALTH_PATH': tmp_path / 'health.json',
        'load_pending_intel': lambda: '', 'load_last_summary': lambda: '',
        'load_recent_published': lambda: '', 'clear_pending_intel': Mock(),
        'log_digest_run': audit, 'save_pending_intel': pending, 'save_summary': save,
    }.items():
        monkeypatch.setattr(main, name, value)
    main.main()

    dedup.close.assert_called_once()
    if outcome in ('approved', 'partial'):
        expected = PARTIAL if outcome == 'partial' else EDITED
        urls = ['https://aenix.io/demo', 'https://example.org/tool'] if outcome == 'partial' else ['https://aenix.io/demo']
        core.send_tg.assert_called_once_with(expected, title='WORLD INTEL BRIEF', chat_id=main.DIGEST_CHAT)
        save.assert_called_once_with(expected)
        assert audit.call_args.args[-1] == expected
        dedup.clusters_for_urls.assert_called_once_with(urls)
        dedup.mark_reported.assert_called_once_with(dedup.clusters_for_urls.return_value)
        collectors.commit_seen.assert_called_once()
    elif outcome == 'quiet':
        polish.assert_not_called()
        core.send_tg.assert_not_called()
        collectors.commit_seen.assert_called_once()
    else:
        core.send_tg.assert_called_once()
        assert core.send_tg.call_args.kwargs['title'] == 'DIGEST FAILURE'
        assert '[INFOSTYLE] held: review rejected the edit: Не указан автор' in capsys.readouterr().out
        assert 'Не указан автор' not in core.send_tg.call_args.args[0]
        pending.assert_called_once()
        collectors.commit_seen.assert_not_called()
        dedup.mark_reported.assert_not_called()
        audit.assert_not_called()
        save.assert_not_called()
