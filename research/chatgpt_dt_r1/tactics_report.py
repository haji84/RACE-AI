"""Extract attributed, as-run tactical facts from public JKA report sections."""
from dataclasses import dataclass
from html import unescape
import re
from unicodedata import normalize


KINDS = ('KAMASHI', 'TSUPPARI', 'MAKURI', 'OSAE', 'BANTE_MAKURI', 'TOBITSUKI')
WINDOWS = ('RED_BOARD', 'BELL', 'FINAL_HOME', 'FINAL_BACK', 'FINAL_CORNER')

_ACTIONS = re.compile(
    r'(?P<BANTE_MAKURI>番手(?:から(?:一気に)?|の)?(?:まく[っり]|捲[っり]))'
    r'|(?P<KAMASHI>カマ[シし]|かま[し]|カマす)'
    r'|(?P<TSUPPARI>突(?:っ|ッ)?張(?:っ|り|る)|つっぱ(?:っ|り|る))'
    r'|(?P<MAKURI>まく[っり]|捲[っり])'
    r'|(?P<OSAE>(?:押さえ|押え|抑え)(?:て)?先行)'
    r'|(?P<TOBITSUKI>飛び(?:付|つ)[いきく])')
_PHASES = re.compile(
    r'(?P<RED_BOARD>赤板|残り2周)|(?P<BELL>打鐘|ジャン)'
    r'|(?P<FINAL_HOME>最終(?:周回の)?ホーム|最終[12](?:コーナー|センター))'
    r'|(?P<FINAL_BACK>最終(?:周回の)?バック)'
    r'|(?P<FINAL_CORNER>最終[34](?:コーナー|センター))')
_SPECULATION = re.compile(r'つもり|なら|狙[うい]|たかった|予定|選択肢|可能性|たら|ようと|ろうと|を想定|を警戒|素振り|そぶり|ふり|フリ|構え|を考え')
_COMPLETION = re.compile(r'^(?:切|き)[っりれらる]')
_QUOTE = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”', re.DOTALL)
_SECTION = re.compile(r'<h[23][^>]*>(.*?)</h[23]>(.*?)(?=<h[23]\b|</article>|$)', re.DOTALL|re.IGNORECASE)
_IMAGE_ID = re.compile(r'''(?:src|href)=["'][^"']*?(\d{8})_(\d{1,2})[Rr]''')
_TAGS = re.compile(r'<[^>]*>')


@dataclass(frozen=True)
class ReportSection:
    day: str
    race_number: int
    text: str
    photo_labels: tuple[str, ...]


def _text(html):
    return normalize('NFKC', unescape(_TAGS.sub('', html)))


def report_sections(html):
    """Require the same race number and date in both heading and race photograph."""
    article = html.partition('<article>')[2]
    for heading, body in _SECTION.findall(article):
        header = _text(heading).strip()
        if re.match(r'^(?:<)?(?:翌日|明日|次走|前検|[0-9]+日目)', header):
            break
        race = re.fullmatch(r'<\s*(\d{1,2})R\s*>', header)
        if not race:
            continue
        number = int(race[1])
        days = {day for day, n in _IMAGE_ID.findall(body) if int(n) == number}
        if len(days) != 1:
            continue
        day, = days
        snippets = re.findall(r'<div\s+class="text"[^>]*>(.*?)</div>', body, re.DOTALL)
        narrative = '。'.join(_text(re.sub(r'<br\s*/?>', '。', block, flags=re.IGNORECASE)) for block in snippets)
        # A rider's comment, including the report's quotation of plans, supplies no label.
        narrative = _QUOTE.sub('', narrative)
        if narrative.strip():
            photos = tuple(_text(label) for label in re.findall(r'<img[^>]+alt="([^"]+)"',body))
            yield ReportSection(f'{day[:4]}-{day[4:6]}-{day[6:]}', number, narrative, photos)


def attributed_actions(text, names):
    """Name/alias keys must resolve to one car in the independently matched field."""
    if not names:
        return ()
    tokens = '|'.join(re.escape(name) for name in sorted(names,key=lambda name:(-len(name),name)))
    subject = re.compile(r'(?P<name>' + tokens + r')(?:選手)?(?:\([^)]{1,15}\))?(?:が|は|も)')
    performed_by = re.compile(r'^(?:たのは、?|た|切った|で襲った|を決めた|を放った)(?P<name>'
                              + tokens + r')(?:選手)?(?=[がはもをのと、,]|$)')
    named_maneuver = re.compile(r'(?P<name>' + tokens + r')の(?:(?:一気|強烈|豪快)な)?$')
    found = set()
    text = _QUOTE.sub('', normalize('NFKC', text))
    for sentence in re.split(r'[。！？\r\n]', text):
        actors = list(subject.finditer(sentence))
        actions = list(_ACTIONS.finditer(sentence))
        for index, action in enumerate(actions):
            actor = next((a for a in reversed(actors) if a.end() <= action.start()), None)
            kind = action.lastgroup
            tail = sentence[action.end():action.end()+14]
            if _SPECULATION.search(tail) or tail.startswith(('屋', '好き', '型')):
                continue
            relative = performed_by.match(sentence[action.end():])
            named = named_maneuver.search(sentence[max(0,action.start()-18):action.start()])
            clause_start = max(sentence.rfind('、', 0, action.start()), sentence.rfind(',', 0, action.start())) + 1
            if relative:
                car, left = names[relative['name']], max(clause_start, action.start()-28)
                if actor and names[actor['name']] != car:
                    left = action.start()
            elif named and re.match(r'に(?:乗|続|合わせ|ピタリ|食い)',tail):
                car, left = names[named['name']], action.start()
            elif actor and action.start()-actor.end() <= 42:
                since_actor = sentence[actor.end():action.start()]
                if (named or re.search(r'^[^、]{0,18}(?:の)?(?:動きに乗|仕掛けに乗|追走)',since_actor)
                     or tail.startswith(('の','を追','を阻','に','を狙','を待'))):
                    continue
                car, left = names[actor['name']], max(clause_start,actor.start()-18)
            else:
                continue
            prior_action = actions[index-1] if index else None
            if prior_action is not None:
                left = max(left,prior_action.end())
            prefix = sentence[left:action.start()]
            phases = list(_PHASES.finditer(prefix))
            phase = phases[-1].lastgroup if phases and action.start()-left-phases[-1].end() <= 28 else None
            if _COMPLETION.match(tail):
                phase = None
            found.add((car, kind, phase))
    observed = {(car, kind) for car, kind, phase in found if phase is not None}
    return tuple(sorted((car, kind, phase or '') for car, kind, phase in found
                        if phase is not None or (car,kind) not in observed))
