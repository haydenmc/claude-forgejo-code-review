from __future__ import annotations

from forgejo_reviewer.diffmap import DiffMap

DIFF = """\
diff --git a/a.txt b/a.txt
index 111..222 100644
--- a/a.txt
+++ b/a.txt
@@ -8,6 +8,7 @@ line 7
 line 8
 line 9
-line 10
+line ten CHANGED
+added line
 line 11
 line 12
 line 13
@@ -27,7 +28,6 @@ line 26
 line 27
 line 28
 line 29
-line 30
 line 31
 line 32
 line 33
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+print("hi")
+--- not a header
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-one
---- also not a header
diff --git a/old name.txt b/new name.txt
similarity index 90%
rename from old name.txt
rename to new name.txt
--- a/old name.txt
+++ b/new name.txt
@@ -1 +1 @@
-x
+y
\\ No newline at end of file
diff --git a/image.png b/image.png
Binary files a/image.png and b/image.png differ
"""


def test_added_and_context_lines_are_commentable_on_the_new_side():
    diff = DiffMap(DIFF)
    assert diff.files["a.txt"].new == {8, 9, 10, 11, 12, 13, 14, 28, 29, 30, 31, 32, 33}
    assert diff.commentable("a.txt", 10)
    assert not diff.commentable("a.txt", 20)  # between the hunks
    assert not diff.commentable("a.txt", 999)


def test_removed_lines_are_commentable_on_the_old_side_only():
    diff = DiffMap(DIFF)
    assert diff.files["a.txt"].old == {10, 30}
    assert diff.commentable("a.txt", 30, "old")
    assert not diff.commentable("a.txt", 29, "old")


def test_new_deleted_and_renamed_files():
    diff = DiffMap(DIFF)
    assert diff.files["new.py"].new == {1, 2}
    assert diff.files["gone.py"].old == {1, 2} and diff.files["gone.py"].new == set()
    assert diff.commentable("new name.txt", 1)
    assert diff.commentable("new name.txt", 1, "old")
    assert not diff.commentable("old name.txt", 1)


def test_content_that_looks_like_headers_does_not_confuse_the_parser():
    assert DiffMap(DIFF).paths == ["a.txt", "gone.py", "new name.txt", "new.py"]


def test_unknown_file_and_empty_diff():
    assert not DiffMap(DIFF).commentable("image.png", 1)
    assert not DiffMap("").commentable("a.txt", 1)


def test_wrong_hunk_counts_do_not_swallow_the_next_hunk():
    diff = DiffMap(DIFF.replace("@@ -8,6 +8,7 @@", "@@ -8,9 +8,9 @@"))
    assert diff.files["a.txt"].old == {10, 30}
    assert diff.commentable("new.py", 1)
