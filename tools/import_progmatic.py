"""Copy a live Alfabe Progmatic timetable into a Ders Programı project, unchanged and locked.

Use it once when moving from Progmatic: the timetable in use at school must not change, so every lesson is
placed exactly where Progmatic has it, with Progmatic's teacher, and locked.

    python tools/import_progmatic.py PROJECT.json PROGMATIC_FOLDER            # report only
    python tools/import_progmatic.py PROJECT.json PROGMATIC_FOLDER --write    # save (backup kept)

PROGMATIC_FOLDER holds TEACHER.PRG, CLSS.PRG and LESSON.PRG (for example C:\\alfabe\\Progmatic\\Program1).
The project must already contain the teachers, classes and lessons; teachers are matched by surname,
classes by grade and section, lessons by short name inside each class. For every lesson the teacher,
the weekly hours and the block format are taken from Progmatic. Anything that cannot be matched stops
the import; nothing is guessed.

Progmatic record layout (all integers are single bytes, strings are length-prefixed cp1254):
  TEACHER.PRG 1261-byte records: [2] name length, [3:] name; [33] short length, [34:] short;
              class code for day d, period p (both from 0) at 379 + 18*d + p.
  CLSS.PRG    872-byte records: [0] class code, [3] grade character, [16] section character;
              lesson code for day d, period p at 242 + 18*d + p.
  LESSON.PRG  69-byte records: [0] lesson code, [2] name length, [3:] name; [33] short length, [34:] short.
"""
import argparse
import sys
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from dersprogrami.checker import check  # noqa: E402
from dersprogrami.model import Placement  # noqa: E402
from dersprogrami.storage import load_project, save_project  # noqa: E402
from dersprogrami.validate import errors  # noqa: E402

TR_UPPER = str.maketrans({"i": "İ", "ı": "I", "ş": "Ş", "ğ": "Ğ", "ü": "Ü", "ö": "Ö", "ç": "Ç"})


def upper_tr(s: str) -> str:
    return s.translate(TR_UPPER).upper().strip()


def _str(rec: bytes, pos: int) -> str:
    n = rec[pos]
    return rec[pos + 1:pos + 1 + n].decode("cp1254")


def _records(folder: Path, name: str, size: int):
    data = (folder / f"{name}.PRG").read_bytes()
    if len(data) % size:
        raise SystemExit(f"{name}.PRG: boyut {len(data)} bayt, {size} baytlık kayıtlara bölünmüyor.")
    return [data[k:k + size] for k in range(0, len(data), size)]


def read_progmatic(folder: Path, days: int, periods: int):
    """Return {(grade, section): {(day, period): (teacher name, lesson short)}} with day/period from 1."""
    lessons = {r[0]: _str(r, 33) for r in _records(folder, "LESSON", 69)}
    classes, class_lesson = {}, {}
    for r in _records(folder, "CLSS", 872):
        key = (int(chr(r[3])), chr(r[16]))
        classes[r[0]] = key
        class_lesson[key] = {(d, p): r[242 + 18 * d + p] for d in range(days) for p in range(periods)}
    grid = defaultdict(dict)
    problems = []
    for r in _records(folder, "TEACHER", 1261):
        teacher = _str(r, 2)
        for d in range(days):
            for p in range(periods):
                code = r[379 + 18 * d + p]
                if not code:
                    continue
                key = classes.get(code)
                if key is None:
                    problems.append(f"{teacher}: {d + 1}. gün {p + 1}. ders bilinmeyen sınıf kodu {code}.")
                    continue
                lcode = class_lesson[key][(d, p)]
                if lcode not in lessons:
                    problems.append(f"{teacher}: {key[0]}-{key[1]} {d + 1}. gün {p + 1}. ders, sınıfta ders yok.")
                    continue
                if (d + 1, p + 1) in grid[key]:
                    problems.append(f"{key[0]}-{key[1]} {d + 1}. gün {p + 1}. ders iki öğretmende.")
                grid[key][(d + 1, p + 1)] = (teacher, lessons[lcode])
    for key, cells in class_lesson.items():
        for (d, p), lcode in cells.items():
            if lcode and (d + 1, p + 1) not in grid[key]:
                problems.append(f"{key[0]}-{key[1]} {d + 1}. gün {p + 1}. ders öğretmensiz.")
    return grid, problems


def runs(periods):
    out, start = [], None
    qs = sorted(periods)
    for i, q in enumerate(qs):
        start = q if start is None else start
        if i == len(qs) - 1 or qs[i + 1] != q + 1:
            out.append((start, q - start + 1))
            start = None
    return out


def build(project, grid):
    """Return (new project, report lines, blocking problems)."""
    report, problems = [], []
    by_surname = defaultdict(list)
    for t in project.teachers:
        by_surname[upper_tr(t.name).split()[-1]].append(t)
    teacher_of = {}
    for cells in grid.values():
        for name, _ in cells.values():
            if name in teacher_of:
                continue
            found = by_surname.get(upper_tr(name).split()[-1], [])
            if len(found) != 1:
                problems.append(f"Öğretmen eşleşmedi: {name} ({len(found)} aday).")
            else:
                teacher_of[name] = found[0]
    if problems:
        return None, report, problems

    lessons = list(project.lessons)
    index = {l.id: i for i, l in enumerate(lessons)}
    placements = []
    for c in project.classes:
        cells = grid.get((c.grade, c.section))
        if not cells:
            problems.append(f"{c.label}: Progmatic'te bu sınıf yok.")
            continue
        slots = defaultdict(list)
        for (d, p), (tname, short) in cells.items():
            slots[upper_tr(short)].append((d, p, tname))
        own = {upper_tr(l.short): l for l in project.lessons_of_class(c.id)}
        for short in sorted(set(own) - set(slots)):
            problems.append(f"{c.label} {own[short].name}: Progmatic'te hiç saati yok.")
        for short, items in sorted(slots.items()):
            lesson = own.get(short)
            if lesson is None:
                problems.append(f"{c.label}: Progmatic dersi '{short}' projede yok.")
                continue
            names = {t for _, _, t in items}
            if len(names) != 1:
                problems.append(f"{c.label} {lesson.name}: birden fazla öğretmen {sorted(names)}.")
                continue
            teacher = teacher_of[names.pop()]
            per_day = defaultdict(list)
            for d, p, _ in items:
                per_day[d].append(p)
            blocks = []
            for d, ps in sorted(per_day.items()):
                for start, length in runs(ps):
                    blocks.append(length)
                    placements.append(Placement(lesson.id, d, start, length, locked=True))
            fmt = tuple(sorted(blocks, reverse=True))
            changes = []
            if lesson.teacher != teacher.id:
                old = project.teacher(lesson.teacher)
                changes.append(f"öğretmen {old.name if old else '-'} -> {teacher.name}")
            if lesson.hours != len(items):
                changes.append(f"saat {lesson.hours} -> {len(items)}")
            if tuple(lesson.format) != fmt:
                changes.append(f"biçim {'+'.join(map(str, lesson.format))} -> {'+'.join(map(str, fmt))}")
            if changes:
                report.append(f"{c.label} {lesson.name}: " + ", ".join(changes))
            lessons[index[lesson.id]] = replace(lesson, teacher=teacher.id, hours=len(items), format=fmt)
    if problems:
        return None, report, problems
    used = {t.id for t in teacher_of.values()}
    lesson_teacher = {l.id: l.teacher for l in lessons}
    busy = defaultdict(set)
    for pl in placements:
        busy[lesson_teacher[pl.lesson]].update(pl.slots())
    teachers = []
    for t in project.teachers:
        if t.id not in used:
            report.append(f"Bilgi: {t.name} Progmatic'te ders almıyor.")
        clash = t.closed & busy[t.id]
        if clash:
            # The timetable in use is the fact: a closed hour it already uses is opened, and reported.
            report.append(f"{t.name}: kapalı saat açıldı, Progmatic'te ders var: "
                          + ", ".join(f"{d}. gün {p}. ders" for d, p in sorted(clash)))
            t = replace(t, closed=t.closed - clash)
        teachers.append(t)
    return (replace(project, teachers=tuple(teachers), lessons=tuple(lessons), placements=tuple(placements)),
            report, problems)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("project")
    ap.add_argument("progmatic_folder")
    ap.add_argument("--write", action="store_true", help="projeyi kaydet (önceki sürüm yedeklenir)")
    args = ap.parse_args(argv)

    project = load_project(args.project)
    grid, problems = read_progmatic(Path(args.progmatic_folder), project.school.days, project.school.max_periods)
    new, report, more = build(project, grid) if not problems else (None, [], [])
    problems += more
    for line in report:
        print(line)
    if problems:
        print("\nAKTARILAMADI:")
        for line in problems:
            print(" -", line)
        return 1
    bad = [i.message for i in errors(new)] + check(new, new.placements)
    if bad:
        print("\nAktarılan program denetimden geçmedi:")
        for line in bad:
            print(" -", line)
        return 1
    print(f"\n{len(new.placements)} yerleşim, hepsi kilitli. Denetim: program geçerli.")
    if args.write:
        save_project(new, args.project)
        print(f"Kaydedildi: {args.project}")
    else:
        print("Yalnızca rapor. Kaydetmek için --write ekleyin.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
