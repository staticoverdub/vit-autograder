#!/usr/bin/env python3
"""
Group Maker — Form skill-balanced student teams from Canvas data.

Classifies students as live (has attendance), async (has submissions but no
attendance), or inactive (excluded), then uses a snake draft by average grade
to build groups of 4-5 within each pool.
"""

import os
import sys

import requests

from config import get_canvas_url, get_config

# ---------------------------------------------------------------------------
# Environment & config helpers
# ---------------------------------------------------------------------------

def load_env_file():
    """Load environment variables from .env file."""
    env_paths = ["/app/.env", "/app/../.env", "../.env", ".env"]
    for env_path in env_paths:
        if os.path.exists(env_path):
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        key, value = key.strip(), value.strip()
                        if not os.environ.get(key):
                            os.environ[key] = value
            return


def get_headers():
    return {"Authorization": f"Bearer {os.environ.get('CANVAS_TOKEN', '')}"}


# ---------------------------------------------------------------------------
# Canvas API helpers (with pagination)
# ---------------------------------------------------------------------------

def paginated_get(url, params=None):
    """GET with automatic Link-header pagination. Returns combined list."""
    items = []
    while url:
        resp = requests.get(url, headers=get_headers(), params=params)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            items.extend(data)
        else:
            items.append(data)
        url = None
        params = None  # params already encoded in the next URL
        for part in resp.headers.get("Link", "").split(","):
            if 'rel="next"' in part:
                url = part.split("<")[1].split(">")[0]
                break
    return items


def fetch_courses(canvas_url):
    url = f"{canvas_url}/api/v1/courses"
    params = {
        "enrollment_type": "teacher",
        "enrollment_state": "active",
        "per_page": 50,
        "include[]": ["total_students"],
    }
    courses = paginated_get(url, params)
    return sorted(
        [c for c in courses if isinstance(c, dict) and c.get("name")],
        key=lambda c: c.get("name", ""),
    )


def fetch_assignments(canvas_url, course_id):
    url = f"{canvas_url}/api/v1/courses/{course_id}/assignments"
    params = {"per_page": 100, "order_by": "due_at"}
    return paginated_get(url, params)


def fetch_students(canvas_url, course_id):
    url = f"{canvas_url}/api/v1/courses/{course_id}/users"
    params = {"enrollment_type[]": "student", "per_page": 100}
    return paginated_get(url, params)


def fetch_bulk_submissions(canvas_url, course_id):
    """Return dict mapping user_id -> list of submission dicts."""
    url = f"{canvas_url}/api/v1/courses/{course_id}/students/submissions"
    params = {"student_ids[]": "all", "grouped": "true", "per_page": 100}
    result = {}
    while url:
        resp = requests.get(url, headers=get_headers(), params=params)
        resp.raise_for_status()
        for entry in resp.json():
            uid = entry.get("user_id")
            if uid is not None:
                result.setdefault(uid, []).extend(entry.get("submissions", []))
        url = None
        params = None
        for part in resp.headers.get("Link", "").split(","):
            if 'rel="next"' in part:
                url = part.split("<")[1].split(">")[0]
                break
    return result


# ---------------------------------------------------------------------------
# Student classification & grading
# ---------------------------------------------------------------------------

def compute_avg_grade(user_submissions, assignments_by_id):
    """Return average score as a percentage (0-100) across graded assignments."""
    total_score = 0.0
    total_possible = 0.0
    for sub in user_submissions:
        aid = sub.get("assignment_id")
        assignment = assignments_by_id.get(aid, {})
        points_possible = assignment.get("points_possible") or 0
        score = sub.get("score")
        if score is not None and points_possible > 0:
            total_score += score
            total_possible += points_possible
    if total_possible == 0:
        return 0.0
    return total_score / total_possible * 100


def classify_students(students, attendance_assignment_id, submissions_by_user, assignments_by_id):
    """Classify students into live, async, inactive.

    Returns (live, async_, inactive) where each entry is
    {"id": int, "name": str, "avg": float}.
    """
    live = []
    async_ = []
    inactive = []

    for student in students:
        uid = student.get("id")
        name = student.get("name", "Unknown")
        subs = submissions_by_user.get(uid, [])

        has_attendance = False
        has_any_graded = False

        for sub in subs:
            if sub.get("assignment_id") == attendance_assignment_id:
                if sub.get("score") is not None or sub.get("submitted_at") is not None:
                    has_attendance = True
            if sub.get("score") is not None:
                aid = sub.get("assignment_id")
                pp = (assignments_by_id.get(aid, {}).get("points_possible") or 0)
                if pp > 0:
                    has_any_graded = True

        avg = compute_avg_grade(subs, assignments_by_id)
        entry = {"id": uid, "name": name, "avg": avg}

        if has_attendance:
            live.append(entry)
        elif has_any_graded:
            async_.append(entry)
        else:
            inactive.append(entry)

    return live, async_, inactive


# ---------------------------------------------------------------------------
# Snake draft grouping
# ---------------------------------------------------------------------------

def snake_draft(students, target_size=4):
    """Distribute students into balanced groups via snake draft.

    Returns a list of groups, each group a list of student dicts.
    """
    if len(students) < 4:
        return [students] if students else []

    n_groups = len(students) // target_size
    if n_groups == 0:
        return [students]

    # If remainder would create a group smaller than 3, reduce group count
    while n_groups > 1 and (len(students) % n_groups) != 0:
        remainder = len(students) - (n_groups * target_size)
        if remainder < 0:
            n_groups -= 1
            continue
        # remainder students get distributed; each group can absorb at most 1 extra
        if remainder <= n_groups:
            break
        n_groups -= 1

    # Sort by average descending
    ranked = sorted(students, key=lambda s: s["avg"], reverse=True)

    groups = [[] for _ in range(n_groups)]
    forward = True
    idx = 0
    for student in ranked:
        groups[idx].append(student)
        if forward:
            if idx == n_groups - 1:
                forward = False
            else:
                idx += 1
        else:
            if idx == 0:
                forward = True
            else:
                idx -= 1

    return groups


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def group_avg(group):
    if not group:
        return 0.0
    return sum(s["avg"] for s in group) / len(group)


def print_groups(live_groups, async_groups):
    if live_groups:
        print("\n=== LIVE GROUPS ===\n")
        for i, group in enumerate(live_groups, 1):
            avg = group_avg(group)
            print(f"  Group {i} (avg: {avg:.0f}%)")
            for s in sorted(group, key=lambda x: x["avg"], reverse=True):
                print(f"    - {s['name']} ({s['avg']:.0f}%)")
            print()

    if async_groups:
        print("=== ASYNC GROUPS ===\n")
        for i, group in enumerate(async_groups, 1):
            avg = group_avg(group)
            print(f"  Group {i} (avg: {avg:.0f}%)")
            for s in sorted(group, key=lambda x: x["avg"], reverse=True):
                print(f"    - {s['name']} ({s['avg']:.0f}%)")
            print()


# ---------------------------------------------------------------------------
# Interactive prompts
# ---------------------------------------------------------------------------

def pick_from_list(items, label_fn, prompt_text):
    """Display numbered list and let the user pick one."""
    for i, item in enumerate(items, 1):
        print(f"  {i}. {label_fn(item)}")
    print()
    while True:
        choice = input(prompt_text).strip()
        if choice.isdigit() and 1 <= int(choice) <= len(items):
            return items[int(choice) - 1]
        print(f"  Please enter a number between 1 and {len(items)}.")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    load_env_file()
    get_config()
    canvas_url = get_canvas_url()

    if not os.environ.get("CANVAS_TOKEN"):
        print("Error: CANVAS_TOKEN not set. Check your .env file.")
        sys.exit(1)

    # 1. Pick a course
    print("Fetching courses...")
    courses = fetch_courses(canvas_url)
    if not courses:
        print("No courses found.")
        sys.exit(1)

    def course_label(c):
        count = c.get("total_students", "?")
        return f"{c['name']}  ({count} students)"

    print(f"\nFound {len(courses)} course(s):\n")
    course = pick_from_list(courses, course_label, "Select a course: ")
    course_id = course["id"]
    print(f"\n> Using: {course['name']}\n")

    # 2. Find attendance assignment
    print("Fetching assignments...")
    assignments = fetch_assignments(canvas_url, course_id)
    assignments_by_id = {a["id"]: a for a in assignments}

    attendance_candidates = [
        a for a in assignments if "roll call attendance" in a.get("name", "").lower()
    ]

    if len(attendance_candidates) == 1:
        attendance_assignment = attendance_candidates[0]
        print(f"  Found attendance assignment: {attendance_assignment['name']}")
    elif len(attendance_candidates) > 1:
        print("\nMultiple attendance assignments found:\n")
        attendance_assignment = pick_from_list(
            attendance_candidates, lambda a: a["name"], "Select the attendance assignment: "
        )
    else:
        print("\nNo 'Roll Call Attendance' assignment found.")
        print("Pick an assignment to use as the attendance marker:\n")
        attendance_assignment = pick_from_list(
            assignments, lambda a: a["name"], "Select assignment: "
        )

    attendance_id = attendance_assignment["id"]

    # 3. Fetch students & submissions
    print("\nFetching students and submissions...")
    students = fetch_students(canvas_url, course_id)
    submissions_by_user = fetch_bulk_submissions(canvas_url, course_id)

    # 4. Classify
    live, async_, inactive = classify_students(
        students, attendance_id, submissions_by_user, assignments_by_id
    )

    print(f"\n  {len(live)} live, {len(async_)} async, {len(inactive)} inactive (excluded)\n")

    # 5. Snake draft
    live_groups = snake_draft(live)
    async_groups = snake_draft(async_)

    # 6. Print results
    print_groups(live_groups, async_groups)

    if not live_groups and not async_groups:
        print("No groups could be formed (not enough active students).")


if __name__ == "__main__":
    main()
