import subprocess
from unittest.mock import Mock

import pytest

from digest_infostyle import InfostyleError, _source_index, polish_digest

DRAFT = '• 🔬 Авторы показали прототип для Kubernetes. [Aenix](https://aenix.io/demo)'
EDITED = '• 🔬 Авторы показали, как работает прототип Kubernetes. [Aenix](https://aenix.io/demo)'
SOURCES = '[Aenix] Авторы показали прототип для Kubernetes. - Link: https://aenix.io/demo'


def test_telegram_source_includes_full_context_without_neighbors(skill):
    url = 'https://t.me/example/123'
    draft = f'• Полёт занял около двух минут. [Telegram]({url})'
    sources = (
        'TELEGRAM CHANNELS:\n\n'
        '[@before] Previous candidate\nLink: https://t.me/example/1234\nContext: Earlier candidate\n\n'
        f'[@example] Claude управляет дроном\n  (1472 views)\nLink: {url}\n'
        'Context: Эксперимент\n\nПоиск картинки\n\nБез плана этажа\n\n'
        'Перелёт занял около двух минут.\n\nШаг — 9 секунд, Claude думает 5,6 секунды.\n\n'
        'Защита не подпускает дрон ближе 0,35 м.\n\n'
        '[@after] Next candidate\nLink: https://t.me/example/125\nContext: Later candidate\n'
    )
    calls = []

    def ask(prompt, _):
        calls.append(prompt)
        return draft if len(calls) == 1 else 'ВЕРДИКТ: PASS'

    assert polish_digest(draft, sources, ask, skill) == draft
    for prompt in calls:
        evidence = prompt.split('<источники>\n', 1)[1].split('\n</источники>', 1)[0]
        assert all(fact in evidence for fact in ('около двух минут', '9 секунд', '5,6 секунды', '0,35 м'))
        assert 'Earlier candidate' not in evidence and 'Later candidate' not in evidence


def test_indexes_pending_records_by_primary_link_only():
    blob = (
        'Link: https://example.org/orphan\nContext: cut pending record\n'
        'X / TWITTER:\n\n[X @a] Post (via rss)\nLink: https://example.org/x\n'
        'Context: See https://example.org/nested\n\n- nested bullet\n'
        'REDDIT FEED:\n\n[r/demo] Reddit post\nLink: https://example.org/reddit\n'
        'Context: Text\nTop comment (19 pts): Comment\n'
        'GLOBAL NEWS:\n[Feed] Story - Link: https://example.org/rss\n'
        '  Summary first line\nSummary continuation\n'
        'OFFICIAL RELEASES:\n[Project] Release - Link: https://example.org/release\n  Release notes\n'
        'GITHUB TRENDING (today, stars>=200):\n- [a/b] Repository - Link: https://example.org/repo\n'
        '  README: documentation\n'
        'CLAUDE PLATFORM RELEASES:\n- Release without a link\n'
    )
    index = _source_index(blob)
    snippets = {url.rsplit('/', 1)[1]: next(iter(blocks)) for url, blocks in index.items()}
    assert set(snippets) == {'x', 'reddit', 'rss', 'release', 'repo'}
    for key, suffix in {'x': '- nested bullet', 'reddit': 'Comment', 'rss': 'Summary continuation',
                        'release': 'Release notes', 'repo': 'README: documentation'}.items():
        assert snippets[key].endswith(suffix)


def test_reports_missing_and_ambiguous_sources(skill, capsys):
    draft = DRAFT + '\n↳ [Детали](https://aenix.io/demo/absent)'
    ask = Mock(side_effect=[draft, 'ВЕРДИКТ: PASS'])
    intelligence = '\n'.join((SOURCES, SOURCES, SOURCES.replace('Авторы', 'Другие авторы')))
    assert len(_source_index(intelligence)['https://aenix.io/demo']) == 2
    assert polish_digest(draft, intelligence, ask, skill) == draft
    assert 'matched=0 missing=1 ambiguous=1' in capsys.readouterr().out
    for call in ask.call_args_list:
        assert '<источники>\n\n</источники>' in call.args[0]


def test_telegram_counters_do_not_make_a_retried_post_ambiguous():
    url = 'https://t.me/example/44'
    post = f'[@example] News\n  (3 views)\nLink: {url}\nContext: Release\n  (3 views)\n'
    retry = post.replace('3 views', '9 views, 2 reactions, 1 forwards', 1)
    no_metrics = post.replace('  (3 views)\n', '', 1)
    pending = 'TELEGRAM CHANNELS:\n\n' + post
    fresh = 'TELEGRAM CHANNELS:\n\n' + retry + '\n' + no_metrics
    blocks = _source_index(pending + '\n' + fresh)[url]
    assert len(blocks) == 1
    assert next(iter(blocks)).endswith('Context: Release\n  (3 views)')
    for changed in (retry.replace('Release', 'Preview'), retry.replace('News', 'Update'),
                    retry.replace('  (3 views)', '  (10 views)')):
        assert len(_source_index(pending + '\n' + changed)[url]) == 2


def test_section_identifies_the_feed_without_other_stories(skill):
    url = 'https://status.example.org'
    draft = f'• Сервис недоступен, по сообщению на Hacker News. [Статус]({url})'
    intel = ('HACKER NEWS (front page):\n- Before - Link: https://example.org/a\n'
             f'- Still down (115 pts) - Link: {url}\n'
             'HABR:\n- After (8 pts) - Link: https://example.org/b')
    ask = Mock(side_effect=[draft, 'ВЕРДИКТ: PASS'])
    assert polish_digest(draft, intel, ask, skill) == draft
    for call in ask.call_args_list:
        evidence = call.args[0].split('<источники>\n')[1].split('</источники>')[0]
        assert 'HACKER NEWS (front page):' in evidence and 'Still down' in evidence
        assert 'Before' not in evidence and 'After' not in evidence
    assert 'HACKER NEWS' not in next(iter(_source_index(intel)['https://example.org/b']))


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


@pytest.mark.parametrize('lead', ['OpenAI выпустила **GPT-6.3 Astra**.', 'Вышла **GPT-6.3 Astra**.'])
def test_update_cannot_regain_release_during_edit(skill, lead, capsys):
    link = '[Канал](https://t.me/example/2557)'
    update = f'• ⬆️ У **GPT-6.3 Astra** режим Persistent втрое дороже Max. {link}'
    repeated = f'• ⬆️ {lead} Режим Persistent втрое дороже Max. {link}'
    source = f'[@example] {lead}\nLink: https://t.me/example/2557\nContext: {repeated}'
    sources = f'{SOURCES}\n\n{source}'
    history = '[11.12 19:29] 🆕 OpenAI открыла доступ к GPT-6.3 Astra. [Анонс](https://example.org/old)'
    ask = Mock(side_effect=[f'{repeated}\n\n{EDITED}', 'ВЕРДИКТ: PASS'])
    result = polish_digest(f'{update}\n\n{DRAFT}', sources, ask, skill, recent_published=history)
    assert result == f'{update}\n\n{EDITED}'
    assert f'<редактура>\n{result}\n</редактура>' in ask.call_args.args[0]
    for call in ask.call_args_list:
        prompt = call.args[0]
        assert f'<опубликовано_за_72ч>\n{history}\n</опубликовано_за_72ч>' in prompt
        evidence = prompt.split('<источники>\n')[1].split('</источники>')[0]
        assert source in evidence and history not in evidence
    assert 'restored' in capsys.readouterr().out


def test_allows_new_release_and_style_edits_to_updates(skill):
    draft = '• 🆕 Вышел инструмент. [X](https://example.org/x)\n\n' + DRAFT.replace('🔬', '⬆️')
    edited = '• 🆕 Команда выпустила инструмент. [X](https://example.org/x)\n\n' + EDITED.replace('🔬', '⬆️')
    ask = Mock(side_effect=[edited, 'ВЕРДИКТ: PASS'])
    assert polish_digest(draft, SOURCES, ask, skill) == edited


def test_restoring_update_cannot_hide_a_changed_link(skill):
    draft = DRAFT.replace('🔬', '⬆️')
    edited = draft.replace('показали', 'выпустили').replace('aenix.io', 'example.com')
    ask = Mock(return_value=edited)
    with pytest.raises(InfostyleError, match='links'):
        polish_digest(draft, SOURCES, ask, skill)
    assert ask.call_count == 2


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

    blocked_source = '- Заявлен переход. - Link: https://example.org/blocked'
    assert polish_digest(FULL, f'{SOURCES}\n{blocked_source}', ask, skill) == PARTIAL
    assert blocked_source in seen[3][0]
    assert blocked_source not in seen[4][0]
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


def test_logs_why_last_item_cannot_be_omitted(skill, capsys):
    fail = 'ВЕРДИКТ: FAIL\nПУНКТЫ: 1\nИсточник не подтверждает деталь.'
    ask = Mock(side_effect=[DRAFT, fail, DRAFT, fail])
    with pytest.raises(InfostyleError, match='review rejected'):
        polish_digest(DRAFT, SOURCES, ask, skill)
    log = capsys.readouterr().out
    for attempt in (1, 2):
        assert f'phase=full attempt={attempt} stage=review result=fail scope=all_items blocked=1 items=1' in log
    assert 'phase=partial attempt=2 stage=selection result=skipped reason=all_items items=1' in log
    assert 'https://' not in log and 'Источник не подтверждает' not in log
    assert ask.call_count == 4


def test_logs_lint_and_contract_failures(skill, capsys):
    result = ('{"passed": false, "score": 81, "findings": '
              '[{"rule": "R2", "line": 3, "text": "not for logs"}]}')
    (skill / 'scripts/slopcheck.py').write_text(f'print({result!r})')
    with pytest.raises(InfostyleError, match='lint gate'):
        polish_digest(DRAFT, SOURCES, lambda *_: EDITED, skill)
    log = capsys.readouterr().out
    assert 'attempt=2 stage=lint result=rejected' in log and 'score=81 findings=R2:3' in log
    assert 'not for logs' not in log

    (skill / 'scripts/slopcheck.py').write_text('print(\'{"passed": true, "measurements": {}}\')')
    with pytest.raises(InfostyleError, match='fields=1:tag,1:links'):
        polish_digest(DRAFT, SOURCES, lambda *_: EDITED.replace('🔬', '🆕').replace('aenix.io', 'example.com'), skill)
    assert 'attempt=2 stage=contract result=rejected' in capsys.readouterr().out


def test_partial_requires_fresh_lint(skill, monkeypatch):
    lint = Mock(side_effect=[FULL, FULL, InfostyleError('lint gate rejected the edit')])
    monkeypatch.setattr('digest_infostyle._lint', lint)
    ask = Mock(side_effect=[FULL, FAIL_ITEM, FULL, FAIL_ITEM])
    with pytest.raises(InfostyleError, match='partial held.*lint gate'):
        polish_digest(FULL, SOURCES, ask, skill)
    assert lint.call_count == 3
    assert lint.call_args.args[1:3] == (PARTIAL, PARTIAL)
    assert ask.call_count == 4


@pytest.mark.parametrize(('final', 'result'), [('ВЕРДИКТ: FAIL\nОшибка выпуска', 'fail'), ('PASS', 'invalid_verdict'),
                                               (None, 'empty'), (subprocess.TimeoutExpired('codex', 1), 'timeout')])
def test_partial_requires_final_pass(skill, final, result, capsys):
    outputs = iter([FULL, FAIL_ITEM, FULL, FAIL_ITEM, final])

    def ask(*_):
        result = next(outputs)
        if isinstance(result, Exception):
            raise result
        return result

    with pytest.raises(InfostyleError, match='partial|timeout'):
        polish_digest(FULL, SOURCES, ask, skill)
    assert f'phase=partial attempt=2 stage=review result={result}' in capsys.readouterr().out


def test_new_blockers_use_current_numbering_and_need_fresh_pass(skill, capsys, monkeypatch):
    import digest_infostyle
    lint = Mock(wraps=digest_infostyle._lint)
    monkeypatch.setattr(digest_infostyle, '_lint', lint)
    edited = FULL.replace(DRAFT, EDITED)
    ask = Mock(side_effect=[edited, FAIL_ITEM, edited, FAIL_ITEM, FAIL_ITEM, 'ВЕРДИКТ: PASS'])
    intel = SOURCES + '\n- Last - Link: https://example.org/tool'
    assert polish_digest(FULL, intel, ask, skill, recent_published='history') == EDITED
    assert lint.call_count == 4 and lint.call_args.args[1:3] == (DRAFT, EDITED)
    assert len({call.args[1] for call in ask.call_args_list}) == 1
    prompt = ask.call_args.args[0]
    assert 'history' in prompt and SOURCES in prompt and 'example.org/tool' not in prompt
    assert f'<черновик>\n{DRAFT}\n</черновик>' in prompt
    assert f'<редактура>\n{EDITED}\n</редактура>' in prompt
    assert 'partial approved; omitted items: 2, 3' in capsys.readouterr().out


@pytest.mark.parametrize('bad', ['3', '1, 2', '1, 1', '1 или 2', '1\nПУНКТЫ: 2'])
def test_partial_rejects_unclear_or_exhausted_selection(skill, bad):
    ask = Mock(side_effect=[FULL, FAIL_ITEM, FULL, FAIL_ITEM, 'ВЕРДИКТ: FAIL\nПУНКТЫ: ' + bad])
    with pytest.raises(InfostyleError, match='partial held'):
        polish_digest(FULL, SOURCES, ask, skill)
    assert ask.call_count == 5


def test_last_survivor_must_pass_review(skill):
    fail_first = 'ВЕРДИКТ: FAIL\nПУНКТЫ: 1'
    ask = Mock(side_effect=[FULL, FAIL_ITEM, FULL, FAIL_ITEM, fail_first, fail_first])
    with pytest.raises(InfostyleError, match='partial held'):
        polish_digest(FULL, SOURCES, ask, skill)
    assert ask.call_count == 6
    assert f'<редактура>\n{LAST}\n</редактура>' in ask.call_args.args[0]


def test_editor_empty_response_has_stage(skill, capsys):
    with pytest.raises(InfostyleError, match='editor returned no text'):
        polish_digest(DRAFT, SOURCES, lambda *_: ' ', skill)
    assert 'phase=full attempt=1 stage=editor result=empty' in capsys.readouterr().out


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


@pytest.mark.parametrize('outcome', ['approved', 'partial', 'reduced_twice', 'quiet', 'held'])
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
    if outcome in ('partial', 'reduced_twice'):
        core.ask_llm.return_value = FULL
        collectors.collect_telegram.return_value += (
            '\n- Date - Link: https://example.org/blocked\n- Tool - Link: https://example.org/tool')
        replies = [FULL, FAIL_ITEM, FULL, FAIL_ITEM]
        if outcome == 'reduced_twice':
            replies.append('ВЕРДИКТ: FAIL\nПУНКТЫ: 1')
        core.ask_codex_editor.side_effect = replies + ['ВЕРДИКТ: PASS']
        polish.side_effect = lambda draft, intelligence, ask, **kw: polish_digest(draft, intelligence, ask, skill, **kw)
    elif outcome == 'held':
        polish.side_effect = InfostyleError('review rejected the edit: Не указан автор')
    audit, pending, save = Mock(), Mock(), Mock()
    history = Mock(return_value='[11.12 19:29] 🆕 Вышла Astra. [Анонс](https://example.org/old)')
    for name, value in {
        'VibeCore': lambda: core, 'Collectors': lambda *_a, **_kw: collectors,
        'EventDedup': lambda **_kw: dedup, 'polish_digest': polish,
        'WORKSPACE': str(tmp_path), 'SOURCE_HEALTH_PATH': tmp_path / 'health.json',
        'load_pending_intel': lambda: '', 'load_last_summary': lambda: '',
        'load_recent_published': history, 'clear_pending_intel': Mock(),
        'log_digest_run': audit, 'save_pending_intel': pending, 'save_summary': save,
    }.items():
        monkeypatch.setattr(main, name, value)
    main.main()

    history.assert_called_once_with()
    assert history.return_value in core.ask_llm.call_args.args[0]
    assert 'из поля Link' in core.ask_llm.call_args.args[0]
    if outcome != 'quiet':
        assert polish.call_args.kwargs['recent_published'] == history.return_value
    if outcome in ('partial', 'reduced_twice'):
        assert core.ask_codex_editor.call_count == (6 if outcome == 'reduced_twice' else 5)
        for call in core.ask_codex_editor.call_args_list:
            assert history.return_value in call.args[0]
    dedup.close.assert_called_once()
    if outcome in ('approved', 'partial', 'reduced_twice'):
        expected, urls = {
            'approved': (EDITED, ['https://aenix.io/demo']),
            'partial': (PARTIAL, ['https://aenix.io/demo', 'https://example.org/tool']),
            'reduced_twice': (LAST, ['https://example.org/tool']),
        }[outcome]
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
