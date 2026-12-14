from app.diff_parser import parse_patch

PATCH = """@@ -1,4 +1,5 @@
 import os
-x = 1
+x = 2
+y = 3
 print(x)
 done = True
@@ -20,2 +21,3 @@ def run():
     a = 1
+    b = 2
     return a
\\ No newline at end of file"""


def test_line_numbers_follow_new_file():
    annotated, commentable, added = parse_patch(PATCH)
    assert added == {2, 3, 22}
    # Context lines are commentable too; removed lines are not.
    assert commentable == {1, 2, 3, 4, 5, 21, 22, 23}


def test_annotated_output_marks_lines():
    annotated, _, _ = parse_patch(PATCH)
    lines = annotated.splitlines()
    assert lines[0].startswith("@@ -1,4 +1,5 @@")
    assert lines[1] == "     1   import os"
    assert lines[2] == "       - x = 1"
    assert lines[3] == "     2 + x = 2"
    assert "No newline" not in annotated
    assert "    22 +     b = 2" in lines


def test_new_file_patch():
    annotated, commentable, added = parse_patch("@@ -0,0 +1,2 @@\n+a\n+b")
    assert added == commentable == {1, 2}
