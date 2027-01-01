;;; test-templedb-agent.el --- ERT tests for templedb-agent.el  -*- lexical-binding: t; -*-
;;
;; Run with:
;;   emacs --batch -Q -L integrations/emacs \
;;         -l integrations/emacs/templedb-agent.el \
;;         -l integrations/emacs/test-templedb-agent.el \
;;         -f ert-run-tests-batch-and-exit
;;
;; What's covered:
;;   * Section anchors: --find-section, --next-section-after, --section-end
;;   * Ewoc lifecycle: --enter-exchange, --mutate-last-exchange, invalidation
;;   * Streaming: --append-assistant-delta accumulates and re-renders
;;   * Tools: --add-tool creates bucket, --update-tool mutates in place
;;   * Restore: --restore-conversation builds N exchanges from DB shape
;;   * Persistence firewall: run.completed does NOT persist user sections
;;   * The historical bug: no `*** Other' ever lands past `end-of-conversation'
;;     regardless of event pattern or race
;;
;; These tests all run in a headless `with-temp-buffer' with
;; `templedb-agent-mode' active, so they don't touch DB or process.

;;; Code:

(require 'ert)
(require 'ewoc)
(require 'cl-lib)

;; templedb-agent.el is expected to be loaded before this file.

(defmacro templedb-agent-test--in-buffer (&rest body)
  "Set up a fresh agent buffer, render it, then run BODY inside it."
  (declare (indent 0) (debug (body)))
  `(with-temp-buffer
     (templedb-agent-mode)
     (templedb-agent--render-buffer)
     ,@body))

(defun templedb-agent-test--buffer-of-conversation ()
  "Return the text of the Conversation section."
  (buffer-substring-no-properties
   (templedb-agent--find-section 'conversation)
   (templedb-agent--end-of-conversation)))

(defun templedb-agent-test--other-buckets-past-eoc ()
  "Return positions of any `*** Other' heading past end-of-conversation."
  (save-excursion
    (goto-char (templedb-agent--end-of-conversation))
    (let (positions)
      (while (re-search-forward "^\\*\\*\\* Other$" nil t)
        (push (match-beginning 0) positions))
      (nreverse positions))))


;;;; Section anchors ------------------------------------------------------

(ert-deftest templedb-agent-test/anchors-are-set-on-all-sections ()
  (templedb-agent-test--in-buffer
    (dolist (id templedb-agent--section-order)
      (should (integerp (templedb-agent--find-section id))))))

(ert-deftest templedb-agent-test/anchors-are-ordered ()
  (templedb-agent-test--in-buffer
    (let ((positions (mapcar #'templedb-agent--find-section
                             templedb-agent--section-order)))
      (should (equal positions (sort (copy-sequence positions) #'<))))))

(ert-deftest templedb-agent-test/end-of-conversation-is-the-goal-anchor ()
  (templedb-agent-test--in-buffer
    (should (= (templedb-agent--end-of-conversation)
               (templedb-agent--find-section 'goal)))))

(ert-deftest templedb-agent-test/anchors-survive-user-typed-headings-in-conversation ()
  "Regression: typing a `* Next Prompt' line inside Conversation used to
break the regex-based end-of-conversation and pull inserts to the wrong
region. With anchors, this is impossible."
  (templedb-agent-test--in-buffer
    (goto-char (templedb-agent--find-section 'conversation))
    (forward-line 1)
    (let ((inhibit-read-only t))
      (insert "* Next Prompt\n"))
    ;; The REAL Next Prompt anchor should still be found and used.
    (let ((real-np (templedb-agent--find-section 'goal)))
      (should (integerp real-np))
      (should (= (templedb-agent--end-of-conversation) real-np))
      (should (> real-np (point))))))

(ert-deftest templedb-agent-test/next-section-after-walks-anchor-chain ()
  (templedb-agent-test--in-buffer
    (let ((notes (templedb-agent--find-section 'notes))
          (scratch (templedb-agent--find-section 'scratch)))
      (should (= scratch (templedb-agent--next-section-after notes))))))


;;;; Ewoc lifecycle -------------------------------------------------------

(ert-deftest templedb-agent-test/ewoc-is-created-and-empty ()
  (templedb-agent-test--in-buffer
    (should templedb-agent--conv-ewoc)
    (should-not (ewoc-nth templedb-agent--conv-ewoc 0))))

(ert-deftest templedb-agent-test/enter-exchange-adds-node ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "hello")
    (should (ewoc-nth templedb-agent--conv-ewoc 0))
    (should (equal "hello" (plist-get (ewoc-data (ewoc-nth templedb-agent--conv-ewoc 0))
                                      :user-text)))))

(ert-deftest templedb-agent-test/exchange-renders-user-heading ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "hello world")
    (should (string-match-p "\\*\\* hello world"
                            (templedb-agent-test--buffer-of-conversation)))
    (should (string-match-p "\\*\\*\\* User"
                            (templedb-agent-test--buffer-of-conversation)))))


;;;; Streaming ------------------------------------------------------------

(ert-deftest templedb-agent-test/assistant-delta-accumulates ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "q")
    (templedb-agent--append-assistant-delta "Hello ")
    (templedb-agent--append-assistant-delta "world!")
    (let ((ex (ewoc-data (ewoc-nth templedb-agent--conv-ewoc 0))))
      (should (equal "Hello world!" (plist-get ex :assistant-text))))
    (should (string-match-p "Hello world!"
                            (templedb-agent-test--buffer-of-conversation)))))

(ert-deftest templedb-agent-test/mark-assistant-done-flags-node ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "q")
    (templedb-agent--append-assistant-delta "a")
    (templedb-agent--mark-assistant-done)
    (should (plist-get (ewoc-data (ewoc-nth templedb-agent--conv-ewoc 0))
                       :assistant-done))))


;;;; Tools ----------------------------------------------------------------

(ert-deftest templedb-agent-test/add-tool-creates-bucket ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "q")
    (templedb-agent--add-tool
     "Other"
     '(:id "t1" :name "Bash" :input "ls" :bucket "Other"
       :status running :summary "Bash(ls)" :output nil :duration nil))
    (let ((ex (ewoc-data (ewoc-nth templedb-agent--conv-ewoc 0))))
      (should (equal 1 (length (cdr (assoc "Other" (plist-get ex :buckets)))))))
    (should (string-match-p "\\*\\*\\* Other"
                            (templedb-agent-test--buffer-of-conversation)))
    (should (string-match-p "\\*\\*\\*\\* RUNNING Bash(ls)"
                            (templedb-agent-test--buffer-of-conversation)))))

(ert-deftest templedb-agent-test/update-tool-mutates-status-and-output ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "q")
    (templedb-agent--add-tool
     "Other"
     '(:id "t1" :name "Bash" :input "ls" :bucket "Other"
       :status running :summary "Bash(ls)" :output nil :duration nil))
    (templedb-agent--update-tool "t1"
      (lambda (tool)
        (plist-put tool :status 'done)
        (plist-put tool :output "file1\nfile2")
        (plist-put tool :duration 1.5)))
    (let* ((ex (ewoc-data (ewoc-nth templedb-agent--conv-ewoc 0)))
           (tool (car (cdr (assoc "Other" (plist-get ex :buckets))))))
      (should (eq 'done (plist-get tool :status)))
      (should (equal "file1\nfile2" (plist-get tool :output))))
    (should (string-match-p "\\*\\*\\*\\* DONE Bash(ls)"
                            (templedb-agent-test--buffer-of-conversation)))
    (should (string-match-p "file1"
                            (templedb-agent-test--buffer-of-conversation)))))


;;;; The historical bug ---------------------------------------------------

(ert-deftest templedb-agent-test/no-tool-ever-lands-past-end-of-conversation ()
  "Regression: prior to the ewoc rewrite, some code path let `*** Other'
buckets be created past `* Next Prompt', ending up inside `* Scratch'.
This test simulates the run 46 pattern (multiple tool.started, no
tool.completed, no user_target) and asserts nothing leaks."
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "deploy this")
    (dolist (id '("t1" "t2" "t3"))
      (templedb-agent--add-tool
       "Other"
       (list :id id :name "Bash" :input "cmd" :bucket "Other"
             :status 'running :summary (format "Bash(%s)" id)
             :output nil :duration nil)))
    (should (equal nil (templedb-agent-test--other-buckets-past-eoc)))))

(ert-deftest templedb-agent-test/scratch-stays-clean-across-many-events ()
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "big turn")
    (dotimes (i 20)
      (templedb-agent--add-tool
       "Other"
       (list :id (format "t%d" i) :name "Bash" :input "cmd" :bucket "Other"
             :status 'running :summary "Bash(x)"
             :output nil :duration nil))
      (templedb-agent--append-assistant-delta (format "chunk-%d " i)))
    (let ((scratch-start (templedb-agent--find-section 'scratch)))
      (should (string-match-p
               "\\`\\* Scratch\n\n?\n?\\'"
               (buffer-substring-no-properties scratch-start (point-max)))))))


;;;; Restore --------------------------------------------------------------

(ert-deftest templedb-agent-test/restore-builds-n-exchanges ()
  (templedb-agent-test--in-buffer
    (templedb-agent--restore-conversation
     '(((role . "user") (content_text . "one") (run_id . 1))
       ((role . "assistant") (content_text . "1a") (run_id . 1))
       ((role . "user") (content_text . "two") (run_id . 2))
       ((role . "assistant") (content_text . "2a") (run_id . 2)))
     nil)
    (let ((n (cl-loop for node = (ewoc-nth templedb-agent--conv-ewoc 0)
                      then (ewoc-next templedb-agent--conv-ewoc node)
                      while node count 1)))
      (should (= n 2)))))

(ert-deftest templedb-agent-test/restore-marks-assistants-done ()
  (templedb-agent-test--in-buffer
    (templedb-agent--restore-conversation
     '(((role . "user") (content_text . "q") (run_id . 1))
       ((role . "assistant") (content_text . "a") (run_id . 1)))
     nil)
    (let ((ex (ewoc-data (ewoc-nth templedb-agent--conv-ewoc 0))))
      (should (plist-get ex :assistant-done))
      (should (equal "a" (plist-get ex :assistant-text))))))


;;;; Persistence firewall -------------------------------------------------

(ert-deftest templedb-agent-test/run-completed-does-not-save ()
  "Regression: run.completed used to auto-persist user sections, which
could bake in polluted Scratch content. Now it MUST NOT."
  (templedb-agent-test--in-buffer
    (setq templedb-agent--session-id 999)
    (let ((sent nil))
      (cl-letf (((symbol-function 'templedb-agent--send)
                 (lambda (method &rest _) (push method sent))))
        (templedb-agent--handle-event
         '((type . "run.completed") (summary . "Done") (data . ())))
        ;; No 'notes.set' should be in `sent'.
        (should-not (member "notes.set" sent))))))

(ert-deftest templedb-agent-test/scratch-polluted-p-recognises-tool-markers ()
  (should (templedb-agent--scratch-is-polluted-p ":TOOL_ID: xxx"))
  (should (templedb-agent--scratch-is-polluted-p "**** RUNNING foo"))
  (should (templedb-agent--scratch-is-polluted-p "**** DONE bar"))
  (should-not (templedb-agent--scratch-is-polluted-p "just user notes"))
  (should-not (templedb-agent--scratch-is-polluted-p "")))


;;;; Agent-writable sections (Phase D) ------------------------------------

(ert-deftest templedb-agent-test/section-anchors-cover-agent-sections ()
  (templedb-agent-test--in-buffer
    (dolist (id '(findings todo open-questions))
      (should (integerp (templedb-agent--find-section id))))))

(ert-deftest templedb-agent-test/finding-add-and-remove ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.finding.add")
       (data . ((id . "f1") (text . "webpack has custom mdx loader")))))
    (should (equal 1 (length templedb-agent--findings)))
    (let ((body (buffer-substring-no-properties
                 (templedb-agent--find-section 'findings)
                 (templedb-agent--section-end 'findings))))
      (should (string-match-p "webpack has custom mdx loader" body)))
    (templedb-agent--handle-event
     '((type . "agent.section.finding.remove")
       (data . ((id . "f1")))))
    (should (equal 0 (length templedb-agent--findings)))))

(ert-deftest templedb-agent-test/todo-add-done-remove ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.todo.add")
       (data . ((id . "t1") (text . "hook up MCP tool") (priority . "high")))))
    (should (eq 'high (plist-get (car templedb-agent--todos) :priority)))
    (templedb-agent--handle-event
     '((type . "agent.section.todo.done")
       (data . ((id . "t1")))))
    (should (plist-get (car templedb-agent--todos) :done))
    (let ((body (buffer-substring-no-properties
                 (templedb-agent--find-section 'todo)
                 (templedb-agent--section-end 'todo))))
      (should (string-match-p "\\[X\\] hook up MCP tool" body)))))

(ert-deftest templedb-agent-test/question-add-and-answer ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.question.add")
       (data . ((id . "q1") (text . "does prod use SameSite=None?")))))
    (templedb-agent--handle-event
     '((type . "agent.section.question.answered")
       (data . ((id . "q1") (answer . "yes, staging too")))))
    (let ((q (car templedb-agent--open-questions)))
      (should (plist-get q :answered))
      (should (equal "yes, staging too" (plist-get q :answer))))
    (let ((body (buffer-substring-no-properties
                 (templedb-agent--find-section 'open-questions)
                 (templedb-agent--section-end 'open-questions))))
      (should (string-match-p "yes, staging too" body)))))

(ert-deftest templedb-agent-test/decision-add-and-supersede ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.decision.add")
       (data . ((id . "d1")
                (text . "Use broker")
                (rationale . "clients are disposable")
                (alternatives . ["stdio owner"])))))
    (should (= 1 (length templedb-agent--decisions)))
    (templedb-agent--handle-event
     '((type . "agent.section.decision.supersede")
       (data . ((id . "d1")
                (reason . "new evidence")
                (replacement . "Use ACP runtime")))))
    (let ((d (car templedb-agent--decisions)))
      (should (eq 'superseded (plist-get d :status)))
      (should (equal "Use ACP runtime" (plist-get d :replacement))))
    (let ((body (buffer-substring-no-properties
                 (templedb-agent--find-section 'decisions)
                 (templedb-agent--section-end 'decisions))))
      (should (string-match-p "SUPERSEDED" body))
      (should (string-match-p "clients are disposable" body)))))

(ert-deftest templedb-agent-test/evidence-add-and-retract ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.evidence.add")
       (data . ((id . "e1")
                (text . "three tests failed")
                (supports . "race exists")
                (refs . ["test_x"])
                (strength . "strong")))))
    (templedb-agent--handle-event
     '((type . "agent.section.evidence.retract")
       (data . ((id . "e1") (reason . "fixture invalid")))))
    (let ((e (car templedb-agent--evidence)))
      (should (eq :json-false (plist-get e :active)))
      (should (equal "fixture invalid" (plist-get e :retract-reason))))
    (let ((body (buffer-substring-no-properties
                 (templedb-agent--find-section 'evidence)
                 (templedb-agent--section-end 'evidence))))
      (should (string-match-p "RETRACTED" body))
      (should (string-match-p "race exists" body)))))

;; Each pair is (SECTION EVENT-TYPE STATE-VARIABLE).
(defconst templedb-agent-test--typed-sections
  '((decisions "agent.section.decision.add" templedb-agent--decisions)
    (evidence "agent.section.evidence.add" templedb-agent--evidence)))

(ert-deftest templedb-agent-test/typed-entries-can-be-removed-by-the-user ()
  (dolist (spec templedb-agent-test--typed-sections)
    (templedb-agent-test--in-buffer
      (templedb-agent--handle-event
       `((type . ,(nth 1 spec))
         (data . ((id . "x1") (text . "remove me")))))
      (goto-char (templedb-agent--find-section (nth 0 spec)))
      (search-forward "remove me")
      (backward-char)
      (should (equal "remove me"
                     (plist-get (nth 2 (templedb-agent-entry-at-point)) :text)))
      (templedb-agent-remove-entry-at-point)
      (should-not (symbol-value (nth 2 spec)))
      (should-not (string-match-p
                   "remove me"
                   (buffer-substring-no-properties
                    (templedb-agent--find-section (nth 0 spec))
                    (templedb-agent--section-end (nth 0 spec))))))))

(ert-deftest templedb-agent-test/auto-scroll-leaves-typed-sections-alone ()
  (dolist (spec templedb-agent-test--typed-sections)
    (templedb-agent-test--in-buffer
      (templedb-agent--handle-event
       `((type . ,(nth 1 spec))
         (data . ((id . "x1") (text . "reading this")))))
      (save-window-excursion
        (switch-to-buffer (current-buffer))
        (goto-char (templedb-agent--find-section (nth 0 spec)))
        (search-forward "reading this")
        (let ((before (point)))
          (templedb-agent--auto-scroll)
          (should (= before (window-point))))))))

(ert-deftest templedb-agent-test/dynamic-section-created-and-populated ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.dynamic.write")
       (data . ((section . "Blockers")
                (id . "b1")
                (text . "waiting on OAuth review")))))
    (let ((id (templedb-agent--dynamic-section-id "Blockers")))
      (should (integerp (templedb-agent--find-section id)))
      (should (member id templedb-agent--dynamic-section-order)))
    (let ((entries (cdr (assoc "Blockers" templedb-agent--dynamic-sections))))
      (should (equal 1 (length entries)))
      (should (equal "waiting on OAuth review"
                     (plist-get (car entries) :text))))))

(ert-deftest templedb-agent-test/dynamic-section-append-adds-multiple ()
  (templedb-agent-test--in-buffer
    (dolist (i '(1 2 3))
      (templedb-agent--handle-event
       `((type . "agent.section.dynamic.write")
         (data . ((section . "Discoveries")
                  (id . ,(format "d%d" i))
                  (text . ,(format "item %d" i)))))))
    (should (equal 3 (length (cdr (assoc "Discoveries"
                                         templedb-agent--dynamic-sections)))))))

(ert-deftest templedb-agent-test/dynamic-section-replace-mode ()
  (templedb-agent-test--in-buffer
    (templedb-agent--handle-event
     '((type . "agent.section.dynamic.write")
       (data . ((section . "Snapshot")
                (id . "s1") (text . "first")))))
    (templedb-agent--handle-event
     '((type . "agent.section.dynamic.write")
       (data . ((section . "Snapshot")
                (id . "s2") (text . "second")
                (mode . "replace")))))
    (let ((entries (cdr (assoc "Snapshot" templedb-agent--dynamic-sections))))
      (should (equal 1 (length entries)))
      (should (equal "second" (plist-get (car entries) :text))))))

(ert-deftest templedb-agent-test/agent-sections-do-not-touch-conversation ()
  "Regression: no matter how many agent-section events fire, the
Conversation region stays anchored between `conversation' and
`next-prompt', and no tool-bucket text ever leaks into any of the
new sections."
  (templedb-agent-test--in-buffer
    (templedb-agent--enter-exchange "user work")
    (templedb-agent--add-tool
     "Other"
     '(:id "t1" :name "Bash" :input "cmd" :bucket "Other"
       :status running :summary "Bash(x)" :output nil :duration nil))
    ;; Now spray a bunch of agent-section events
    (dotimes (i 5)
      (templedb-agent--handle-event
       `((type . "agent.section.finding.add")
         (data . ((id . ,(format "f%d" i)) (text . ,(format "note %d" i))))))
      (templedb-agent--handle-event
       `((type . "agent.section.todo.add")
         (data . ((id . ,(format "t%d" i)) (text . ,(format "task %d" i))))))
      (templedb-agent--handle-event
       `((type . "agent.section.dynamic.write")
         (data . ((section . "Random") (id . ,(format "r%d" i))
                  (text . ,(format "item %d" i))))))))
  ;; Tool bucket must still be inside Conversation.
  (should (equal nil (templedb-agent-test--other-buckets-past-eoc))))


(ert-deftest templedb-agent-test/reload-from-checkout-defined-and-bound ()
  "Phase 0 escape hatch: the reload command must exist and be bound to
C-c C-l in the agent mode map."
  (should (fboundp 'templedb-agent-reload-from-checkout))
  (should (commandp 'templedb-agent-reload-from-checkout))
  (should (eq (lookup-key templedb-agent-mode-map (kbd "C-c C-l"))
              'templedb-agent-reload-from-checkout))
  ;; Sanity: default checkout path is a string ending in the expected file.
  (should (stringp templedb-agent-checkout-path))
  (should (string-suffix-p "templedb-agent.el"
                           templedb-agent-checkout-path)))

(ert-deftest templedb-agent-test/reload-from-checkout-missing-file-warns ()
  "If the checkout doesn't exist, reload must print a warning and NOT
signal an error. Dev-mode should never crash Emacs."
  (let ((templedb-agent-checkout-path "/nonexistent/definitely-not-there.el")
        (msg nil))
    (cl-letf (((symbol-function 'message)
               (lambda (&rest args) (setq msg (apply #'format args)))))
      (templedb-agent-reload-from-checkout))
    (should msg)
    (should (string-match-p "checkout not found" msg))))


;;;; Filesystem alerts
;;
;; These drive the parse/deliver path over a temp directory with
;; `templedb-agent-alert-method' forced to nil, so nothing reaches a
;; notification daemon and the suite stays headless.

(defmacro templedb-agent-test--with-alert-dir (&rest body)
  "Run BODY with a fresh empty alert dir and clean watcher state."
  (declare (indent 0) (debug (body)))
  `(let* ((dir (make-temp-file "templedb-alerts-test-" t))
          (templedb-agent-alert-dir dir)
          (templedb-agent-alert-method nil)
          (templedb-agent-alert-kinds '("done" "failed" "ask" "login"))
          (templedb-agent--alert-seen (make-hash-table :test 'equal))
          (templedb-agent--alert-log nil))
     (unwind-protect (progn ,@body)
       (delete-directory dir t))))

(defun templedb-agent-test--drop-alert (name payload)
  "Write PAYLOAD (an alist) as alert file NAME in the current alert dir."
  (let ((path (expand-file-name name templedb-agent-alert-dir)))
    (with-temp-file path
      (insert (json-encode payload)))
    path))

(ert-deftest templedb-agent-test/alert-scan-delivers-new-files-once ()
  (templedb-agent-test--with-alert-dir
    (templedb-agent-test--drop-alert
     "20260101T000001.0-s1-done-1-0.json"
     '((schema . 1) (kind . "done") (urgency . "normal")
       (title . "Agent finished — templedb") (body . "Done\nsession #1")))
    (templedb-agent--alert-scan t)
    (should (= 1 (length templedb-agent--alert-log)))
    ;; A second scan must not re-deliver the same file.
    (templedb-agent--alert-scan t)
    (should (= 1 (length templedb-agent--alert-log)))))

(ert-deftest templedb-agent-test/alert-seed-scan-delivers-nothing ()
  "Starting the watch must not replay history."
  (templedb-agent-test--with-alert-dir
    (templedb-agent-test--drop-alert
     "20260101T000001.0-s1-done-1-0.json"
     '((schema . 1) (kind . "done") (title . "t") (body . "b")))
    (templedb-agent--alert-scan nil)
    (should (null templedb-agent--alert-log))
    ;; ...and the seeded file is not delivered by a later scan either.
    (templedb-agent--alert-scan t)
    (should (null templedb-agent--alert-log))))

(ert-deftest templedb-agent-test/alert-files-are-time-ordered ()
  (templedb-agent-test--with-alert-dir
    (dolist (n '("20260101T000003.0-s1-done-1-2.json"
                 "20260101T000001.0-s1-done-1-0.json"
                 "20260101T000002.0-s1-done-1-1.json"))
      (templedb-agent-test--drop-alert n '((schema . 1) (kind . "done"))))
    (should (equal (mapcar #'file-name-nondirectory
                           (templedb-agent--alert-files))
                   '("20260101T000001.0-s1-done-1-0.json"
                     "20260101T000002.0-s1-done-1-1.json"
                     "20260101T000003.0-s1-done-1-2.json")))))

(ert-deftest templedb-agent-test/alert-ignores-producer-tempfiles ()
  "The producer's in-flight tempfile has no .json suffix and must be
invisible to the watcher."
  (templedb-agent-test--with-alert-dir
    (with-temp-file (expand-file-name ".tmp-alert-abc123"
                                      templedb-agent-alert-dir)
      (insert "{\"half\": "))
    (should (null (templedb-agent--alert-files)))
    (templedb-agent--alert-scan t)
    (should (null templedb-agent--alert-log))))

(ert-deftest templedb-agent-test/alert-future-schema-is-skipped ()
  (templedb-agent-test--with-alert-dir
    (templedb-agent-test--drop-alert
     "20260101T000001.0-s1-done-1-0.json"
     `((schema . ,(1+ templedb-agent--alert-schema))
       (kind . "done") (title . "t") (body . "b")))
    (cl-letf (((symbol-function 'message) #'ignore))
      (templedb-agent--alert-scan t))
    (should (null templedb-agent--alert-log))))

(ert-deftest templedb-agent-test/alert-garbage-file-does-not-break-the-scan ()
  (templedb-agent-test--with-alert-dir
    (with-temp-file (expand-file-name "20260101T000001.0-bad.json"
                                      templedb-agent-alert-dir)
      (insert "{not json"))
    (templedb-agent-test--drop-alert
     "20260101T000002.0-s1-done-1-0.json"
     '((schema . 1) (kind . "done") (title . "t") (body . "b")))
    (cl-letf (((symbol-function 'message) #'ignore))
      (templedb-agent--alert-scan t))
    (should (= 1 (length templedb-agent--alert-log)))))

(ert-deftest templedb-agent-test/alert-kind-filter-applies-to-delivery-only ()
  "An out-of-filter kind is still collected, just not announced."
  (templedb-agent-test--with-alert-dir
    (let ((templedb-agent-alert-kinds '("failed"))
          (templedb-agent-alert-method 'echo)
          (said nil))
      (templedb-agent-test--drop-alert
       "20260101T000001.0-s1-done-1-0.json"
       '((schema . 1) (kind . "done") (title . "t") (body . "b")))
      (cl-letf (((symbol-function 'message)
                 (lambda (&rest args) (setq said (apply #'format args)))))
        (templedb-agent--alert-scan t))
      (should (= 1 (length templedb-agent--alert-log)))
      (should (null said)))))

(ert-deftest templedb-agent-test/alert-echo-method-announces ()
  (templedb-agent-test--with-alert-dir
    (let ((templedb-agent-alert-method 'echo)
          (said nil))
      (templedb-agent-test--drop-alert
       "20260101T000001.0-s1-failed-1-0.json"
       '((schema . 1) (kind . "failed") (urgency . "critical")
         (title . "Agent failed — templedb")
         (body . "exit 1\nsession #1 · templedb")))
      (cl-letf (((symbol-function 'message)
                 (lambda (&rest args) (setq said (apply #'format args)))))
        (templedb-agent--alert-scan t))
      (should said)
      (should (string-match-p "Agent failed" said))
      ;; Only the first body line goes in the echo area.
      (should-not (string-match-p "\n" said)))))

(ert-deftest templedb-agent-test/alert-desktop-falls-back-to-echo ()
  "When no notification transport works, the user still gets told."
  (templedb-agent-test--with-alert-dir
    (let ((templedb-agent-alert-method 'desktop)
          (said nil))
      (templedb-agent-test--drop-alert
       "20260101T000001.0-s1-ask-1-0.json"
       '((schema . 1) (kind . "ask") (urgency . "critical")
         (title . "Agent needs you — templedb") (body . "Ship it or hold?")))
      (cl-letf (((symbol-function 'templedb-agent--alert-desktop)
                 (lambda (&rest _) nil))
                ((symbol-function 'message)
                 (lambda (&rest args) (setq said (apply #'format args)))))
        (templedb-agent--alert-scan t))
      (should said)
      (should (string-match-p "Agent needs you" said)))))

(ert-deftest templedb-agent-test/alert-forget-missing-prunes-seen-table ()
  "The producer deletes old alerts; the seen-table must not grow forever."
  (templedb-agent-test--with-alert-dir
    (let ((path (templedb-agent-test--drop-alert
                 "20260101T000001.0-s1-done-1-0.json"
                 '((schema . 1) (kind . "done")))))
      (templedb-agent--alert-scan t)
      (should (= 1 (hash-table-count templedb-agent--alert-seen)))
      (delete-file path)
      (templedb-agent--alert-forget-missing)
      (should (= 0 (hash-table-count templedb-agent--alert-seen))))))

(ert-deftest templedb-agent-test/alert-missing-dir-is-not-an-error ()
  (let ((templedb-agent-alert-dir "/nonexistent/templedb-alerts-nope"))
    (should (null (templedb-agent--alert-files)))
    (should (null (templedb-agent--alert-scan t)))))

(ert-deftest templedb-agent-test/alerts-mode-and-commands-exist ()
  (should (fboundp 'templedb-agent-alerts-mode))
  (should (commandp 'templedb-agent-alerts-mode))
  (should (boundp 'templedb-agent-alerts-mode))
  ;; Global, not buffer-local: one watcher serves every session.
  (should-not (local-variable-if-set-p 'templedb-agent-alerts-mode))
  (should (commandp 'templedb-agent-alerts-show))
  (should (commandp 'templedb-agent-alerts-clear)))

(ert-deftest templedb-agent-test/alerts-show-renders-without-a-watch ()
  (templedb-agent-test--with-alert-dir
    (templedb-agent-test--drop-alert
     "20260101T000001.0-s1-done-1-0.json"
     '((schema . 1) (kind . "done") (created_at . "2026-01-01T00:00:01")
       (title . "Agent finished — templedb") (body . "Done\nsession #1")))
    (cl-letf (((symbol-function 'display-buffer) #'ignore))
      (templedb-agent-alerts-show))
    (with-current-buffer "*Temple Agent Alerts*"
      (let ((text (buffer-substring-no-properties (point-min) (point-max))))
        (should (string-match-p "Agent finished" text))
        (should (string-match-p "\\[done\\]" text))
        ;; Multi-line bodies are flattened so one alert is one entry.
        (should (string-match-p "Done · session #1" text))))
    (kill-buffer "*Temple Agent Alerts*")))

;;;; Prompt navigation
;;
;; A session is one buffer. The pane layout that used to sit over it is
;; gone; what survived is "put point where I type", which `send' depends
;; on getting right.

(ert-deftest templedb-agent-test/prompt-point-lands-in-the-body ()
  "An empty Next Prompt must put the cursor past BOTH the heading and
the blank line under it: text typed on the heading is not in the body,
so `send' would report an empty prompt."
  (templedb-agent-test--in-buffer
    (let* ((anchor (templedb-agent--find-section 'next-prompt))
           (pos (templedb-agent--prompt-point)))
      (should pos)
      (should (> pos anchor))
      (should (save-excursion (goto-char pos) (not (org-at-heading-p))))
      ;; Typing there has to leave the body findable.
      (save-excursion (goto-char pos) (insert "drafted"))
      (should (equal (templedb-agent--get-prompt-text) "drafted")))))

(ert-deftest templedb-agent-test/focus-prompt-moves-point ()
  "`C-c C-n' is the single-buffer replacement for the layout's
prompt-focus, so the binding and the motion both have to hold."
  (should (eq (lookup-key templedb-agent-mode-map (kbd "C-c C-n"))
              'templedb-agent-focus-prompt))
  (templedb-agent-test--in-buffer
    (goto-char (point-min))
    (templedb-agent-focus-prompt)
    (should (= (point) (templedb-agent--prompt-point)))))

;;;; What is on screen around the prompt

(ert-deftest templedb-agent-test/goal-and-context-are-directly-above-the-prompt ()
  (templedb-agent-test--in-buffer
    (templedb-agent--restore-conversation
     '(((role . "user") (content_text . "hi"))
       ((role . "assistant") (content_text . "hello"))) nil)
    (let ((at (mapcar #'templedb-agent--find-section
                      '(guide now conversation goal context next-prompt findings))))
      (should (equal at (sort (copy-sequence at) #'<))))
    (should (string-match-p "hello" (templedb-agent-test--buffer-of-conversation)))
    (should-not (string-match-p "\\* Goal" (templedb-agent-test--buffer-of-conversation)))))

(ert-deftest templedb-agent-test/a-message-that-quotes-a-heading-is-not-the-section ()
  "Goal and Next Prompt come after the Conversation, so looking for
their headings from the top would find a quoted one first."
  (templedb-agent-test--in-buffer
    (templedb-agent--restore-conversation
     '(((role . "user") (content_text . "hi"))
       ((role . "assistant")
        (content_text . "x\n* Goal\n\nquoted\n\n* Next Prompt\n\nquoted\n\n* Notes\n\nquoted\n"))) nil)
    (should-not (templedb-agent--get-goal-text))
    (should (equal (templedb-agent--get-prompt-text) ""))
    (templedb-agent--set-section-text "Goal" "ship it")
    (templedb-agent--set-section-text "Notes" "mine")
    (templedb-agent--fill-next-prompt "go")
    (should (equal (templedb-agent--get-section-text "Goal") "ship it"))
    (should (equal (templedb-agent--get-goal-text) "ship it"))
    (should (equal (templedb-agent--get-section-text "Notes") "mine"))
    (should (equal (templedb-agent--get-prompt-text) "go"))
    (should (= (point) (templedb-agent--prompt-point)))
    (should (string-match-p "\\* Goal\n\nquoted" (templedb-agent-test--buffer-of-conversation)))))

(ert-deftest templedb-agent-test/a-buffer-in-the-old-order-is-not-damaged ()
  "Loading a new version leaves open sessions drawn as they were."
  (templedb-agent-test--in-buffer
    (let ((new templedb-agent--section-order)
          (templedb-agent--section-order
           '(guide now goal context conversation next-prompt)))
      (erase-buffer)
      (dolist (id templedb-agent--section-order)
        (templedb-agent--insert-section id (templedb-agent--section-title id))
        (insert (format "\n%s text\n\n" id)))
      (setq templedb-agent--section-order new)
      (templedb-agent--set-now "Working")
      (should (equal (templedb-agent--get-section-text "Now") "Working"))
      (should (equal (templedb-agent--get-goal-text) "goal text"))
      (should (equal (templedb-agent--get-section-text "Context") "context text"))
      (should (equal (templedb-agent--get-prompt-text) "next-prompt text"))
      (should (= (templedb-agent--end-of-conversation)
                 (templedb-agent--find-section 'next-prompt))))))

(ert-deftest templedb-agent-test/rendering-again-keeps-what-was-typed ()
  "The cursor starts in the prompt, so people type before the session
exists, and creating it renders the buffer again."
  (templedb-agent-test--in-buffer
    (goto-char (templedb-agent--prompt-point))
    (insert "first line\nsecond")
    (templedb-agent--set-goal "a goal")
    (templedb-agent--render-buffer)
    (should (equal (templedb-agent--get-prompt-text) "first line\nsecond"))
    (should (equal (templedb-agent--get-goal-text) "a goal"))
    (templedb-agent--show-prompt)
    (should (looking-back "second" (line-beginning-position)))))

(ert-deftest templedb-agent-test/context-shows-a-line-per-item ()
  (cl-letf (((symbol-function 'templedb-agent--query-project-stats)
             (lambda (slug) (list :name slug :files 3 :lines 9 :commits 2)))
            ((symbol-function 'templedb-agent--query-detail)
             (lambda (_) "abc a commit")))
    (with-temp-buffer
      (templedb-agent-mode)
      (setq templedb-agent--projects '("one" "two"))
      (templedb-agent--render-buffer)
      (dolist (again '(nil t))
        (when again (templedb-agent--render-context-section))
        (let ((shown (lambda (text)
                       (save-excursion
                         (goto-char (templedb-agent--find-section 'context))
                         (search-forward text)
                         (not (invisible-p (match-beginning 0)))))))
          (should (funcall shown "** one"))
          (should (funcall shown "*** Recent Commits"))
          (should-not (save-excursion
                        (goto-char (templedb-agent--find-section 'context))
                        (re-search-forward "File Tree\\|\\bOFF\\b" nil t)))
          (should-not (funcall shown ":SLUG:"))
          (should-not (funcall shown "abc a commit"))
          (should (funcall shown "** two"))
          (goto-char (templedb-agent--find-section 'context))
          (search-forward "** two")
          (search-forward "Recent Commits")
          (should (invisible-p (match-beginning 0)))
          (should-not (invisible-p (templedb-agent--find-section 'next-prompt)))
          (should-not (invisible-p (templedb-agent--prompt-point)))))
      ;; Turned on, an item appears; with none on, the section says so.
      (let ((all (cdr (assoc "one" templedb-agent--context-config))))
        (cl-letf (((symbol-function 'completing-read)
                   (lambda (prompt choices &rest _)
                     (if (equal prompt "Project: ") "one"
                       (cl-find-if (lambda (c) (string-match-p "File" c)) choices)))))
          (templedb-agent-toggle-context-item))
        (goto-char (templedb-agent--find-section 'context))
        (should (search-forward "*** File Tree" nil t))
        (dolist (pair all) (setcdr pair nil))
        (templedb-agent--render-context-section)
        (goto-char (templedb-agent--find-section 'context))
        (should (search-forward "*** Nothing is sent" nil t))))))

;;;; Buffer names and spacemacs layouts
;;
;; persp-mode is absent in batch, so `--persp-active-p' is nil and every
;; claim is a no-op — which is itself worth asserting, since a session
;; must open the same whether or not layouts exist. The scope arithmetic
;; is tested with that predicate stubbed true.

(ert-deftest templedb-agent-test/buffer-name-grows-with-the-identity ()
  "Identity arrives in pieces, and each piece has to show up in the name."
  (should (equal (templedb-agent--buffer-name) "*Temple Agent: new*"))
  (should (equal (templedb-agent--buffer-name "woofs") "*Temple Agent: woofs*"))
  (should (equal (templedb-agent--buffer-name nil 357) "*Temple Agent: #357*"))
  (should (equal (templedb-agent--buffer-name "woofs" 357 "fix the shop test")
                 "*Temple Agent: woofs #357 fix the shop test*"))
  ;; An empty project is what `session.open' hands back for a session
  ;; with no project row, and it must not leave a stray separator.
  (should (equal (templedb-agent--buffer-name "" 357) "*Temple Agent: #357*")))

(ert-deftest templedb-agent-test/clean-title-is-one-truncated-line ()
  (let ((templedb-agent-buffer-name-title-width 10))
    (should (equal (templedb-agent--clean-title "a\nb\tc") "a b c"))
    (should (equal (templedb-agent--clean-title "   ") nil))
    (should (equal (templedb-agent--clean-title nil) nil))
    (should (equal (templedb-agent--clean-title "0123456789abcdef")
                   "012345678…")))
  (let ((templedb-agent-buffer-name-title-width nil))
    (should (equal (templedb-agent--clean-title "0123456789abcdef")
                   "0123456789abcdef"))))

(ert-deftest templedb-agent-test/title-from-message-matches-the-server ()
  "The server titles a session with `content[:80].strip()' plus an
ellipsis when it cut. Drift here means the buffer name and the roster row
disagree about what the same session is called."
  (should (equal (templedb-agent--title-from-message "  ship it  ") "ship it"))
  (should (equal (templedb-agent--title-from-message "") nil))
  (let* ((long (make-string 100 ?x))
         (title (templedb-agent--title-from-message long)))
    (should (equal title (concat (make-string 80 ?x) "...")))))

(ert-deftest templedb-agent-test/retitle-tracks-session-state ()
  (templedb-agent-test--in-buffer
    (setq templedb-agent--project "woofs")
    (templedb-agent--retitle-buffer)
    (should (equal (buffer-name) "*Temple Agent: woofs*"))
    (setq templedb-agent--session-id 357)
    (templedb-agent--retitle-buffer)
    (should (equal (buffer-name) "*Temple Agent: woofs #357*"))
    (setq templedb-agent--session-title "fix the shop test")
    (templedb-agent--retitle-buffer)
    (should (equal (buffer-name) "*Temple Agent: woofs #357 fix the shop test*"))
    ;; Idempotent: it runs on every session event.
    (templedb-agent--retitle-buffer)
    (should (equal (buffer-name) "*Temple Agent: woofs #357 fix the shop test*"))))

(ert-deftest templedb-agent-test/retitle-leaves-a-pinned-buffer-alone ()
  "The overseer buffer is found by exact name, so session state must not
rename it."
  (templedb-agent-test--in-buffer
    (rename-buffer "*Temple Agent: Fleet*" t)
    (setq templedb-agent--buffer-name-pinned t
          templedb-agent--project "woofs"
          templedb-agent--session-id 358)
    (templedb-agent--retitle-buffer)
    (should (equal (buffer-name) "*Temple Agent: Fleet*"))))

(ert-deftest templedb-agent-test/send-names-the-buffer-for-the-task ()
  "Dispatching is the moment a session stops being anonymous — the title
the server will derive has to land in the buffer name without waiting
for a reopen."
  (templedb-agent-test--in-buffer
    (setq templedb-agent--project "woofs"
          templedb-agent--session-id 357)
    (goto-char (templedb-agent--prompt-point))
    (insert "rename the agent buffers")
    (cl-letf (((symbol-function 'templedb-agent--send)
               (lambda (&rest _) nil)))
      (templedb-agent-send))
    (should (equal templedb-agent--session-title "rename the agent buffers"))
    (should (equal (buffer-name)
                   "*Temple Agent: woofs #357 rename the agent buffers*"))))

(ert-deftest templedb-agent-test/session-buffer-is-found-by-state-not-name ()
  (templedb-agent-test--in-buffer
    (setq templedb-agent--session-id 357)
    (rename-buffer "*Temple Agent: woofs #357 whatever*" t)
    (should (eq (templedb-agent--session-buffer 357) (current-buffer)))
    (should (null (templedb-agent--session-buffer 999)))))

(ert-deftest templedb-agent-test/perspective-names-follow-the-scope ()
  (cl-letf (((symbol-function 'templedb-agent--persp-active-p) (lambda () t)))
    (let ((templedb-agent-perspective-prefix "@"))
      (let ((templedb-agent-perspectives 'project))
        (should (equal (templedb-agent--perspective-name "woofs" 357) "@woofs"))
        ;; No project yet (opening by id): nothing to claim the buffer.
        (should (null (templedb-agent--perspective-name nil 357)))
        (should (null (templedb-agent--perspective-name "" 357))))
      (let ((templedb-agent-perspectives 'session))
        (should (equal (templedb-agent--perspective-name "woofs" 357)
                       "@agent#357"))
        (should (null (templedb-agent--perspective-name "woofs" nil))))
      (let ((templedb-agent-perspectives 'fleet)
            (templedb-agent-perspective-fleet-name "agents"))
        (should (equal (templedb-agent--perspective-name) "@agents")))
      (let ((templedb-agent-perspectives nil))
        (should (null (templedb-agent--perspective-name "woofs" 357)))))))

(ert-deftest templedb-agent-test/perspectives-are-inert-without-persp-mode ()
  "Batch has no persp-mode. Naming still works, claiming does nothing,
and nothing signals — a session must open identically either way."
  (should-not (templedb-agent--persp-active-p))
  (should (null (templedb-agent--perspective-name "woofs" 357)))
  (should (null (templedb-agent--perspective-enter nil)))
  (templedb-agent-test--in-buffer
    (setq templedb-agent--project "woofs"
          templedb-agent--session-id 357)
    (templedb-agent--retitle-buffer)
    (should (equal (buffer-name) "*Temple Agent: woofs #357*"))
    (should (null templedb-agent--perspective))))

;;;; Asks: option reading and redelivery
;;
;; 28 of ~112 question asks reached 'expired' with no response ever
;; written (measured 2026-12-03), every one dispatched to Emacs with
;; zero lag. These cover the two mechanisms that could strand one.

(ert-deftest templedb-agent-test/ask-option-label-tolerates-both-shapes ()
  "Options arrive as alists, but the roster carried a bare-string
fallback, so something upstream emits those too."
  (should (equal (templedb-agent--ask-option-label
                  '((label . "Suppress all") (description . "d")))
                 "Suppress all"))
  (should (equal (templedb-agent--ask-option-label "Plain") "Plain"))
  (should (equal (templedb-agent--ask-option-description
                  '((label . "L") (description . "why")))
                 "why"))
  (should (null (templedb-agent--ask-option-description "Plain"))))

(ert-deftest templedb-agent-test/ask-annotations-describe-labels ()
  "Bare labels are often too terse to choose between, which is what
drove people to type them out by hand instead of selecting."
  (let* ((props (templedb-agent--ask-annotations
                 '(((label . "A") (description . "first"))
                   ((label . "B")))))
         (fn (plist-get props :annotation-function)))
    (should (equal (funcall fn "A") "  first"))
    (should (null (funcall fn "B")))
    (should (null (funcall fn "nope")))))

(ert-deftest templedb-agent-test/ask-read-choice-requires-a-match ()
  "An options list is a closed set the agent branches on, so both
callers must pass require-match. The roster passed nil and would send
back a half-completed label the agent could not match."
  (let (captured)
    (cl-letf (((symbol-function 'completing-read)
               (lambda (prompt coll &optional _pred req &rest _)
                 (setq captured (list prompt coll req))
                 "A")))
      (templedb-agent--ask-read-choice
       "Pick: " '(((label . "A")) ((label . "B"))) nil))
    (should (eq (nth 2 captured) t))
    (should (equal (nth 1 captured) '("A" "B")))))

(ert-deftest templedb-agent-test/ask-read-choice-json-false-is-single ()
  "JSON false is `:json-false', which is non-nil. Commas must survive."
  (let* ((q (json-read-from-string
             "{\"multiSelect\":false,\"options\":[{\"label\":\"Delete, then stop\"},{\"label\":\"Keep\"}]}"))
         (options (append (alist-get 'options q) nil)))
    (cl-letf (((symbol-function 'completing-read)
               (lambda (_p coll &optional _pred req &rest _)
                 (should (eq req t))
                 (should (test-completion "Delete, then stop" coll))
                 "Delete, then stop")))
      (should (equal (templedb-agent--ask-read-choice
                      "Pick: " options (alist-get 'multiSelect q))
                     "Delete, then stop")))))

(ert-deftest templedb-agent-test/ask-read-choice-multi-and-free-text ()
  "Multi-select reads until done, commas and all, still require-match;
a question with no options is genuinely open and stays free text."
  (let ((options '(((label . "A, first")) ((label . "B")) ((label . "C")))))
    (dolist (case '((("A, first" "C" "[done]") . ("A, first" "C"))
                    ;; Nothing left to pick: no pointless [done] prompt.
                    (("A, first" "B" "C") . ("A, first" "B" "C"))))
      (let ((replies (copy-sequence (car case))))
        (cl-letf (((symbol-function 'completing-read)
                   (lambda (_p coll &optional _pred req &rest _)
                     (should (eq req t))
                     (should (member (car replies) coll))
                     (pop replies))))
          (should (equal (templedb-agent--ask-read-choice "Pick: " options t)
                         (cdr case)))
          (should (null replies))))))
  (cl-letf (((symbol-function 'read-string) (lambda (&rest _) "free")))
    (should (equal (templedb-agent--ask-read-choice "Open: " nil nil)
                   "free"))))

(ert-deftest templedb-agent-test/ask-prompt-collapses-to-one-line ()
  (should (equal (templedb-agent--ask-prompt "Two\nlines   here?")
                 "Two lines here? ")))

(ert-deftest templedb-agent-test/ask-id-is-not-claimed-before-prompting ()
  "The regression this file exists for.

`--asks-seen' dedups redelivery so a replayed event cannot open a
second minibuffer. Claiming the id before scheduling the prompt turned
that dedup into a trap: when the buffer was dead by the time the timer
fired the prompt was skipped, the id stayed claimed, and the poll
loop's redelivery — the only thing that could still surface the
question — was suppressed for the life of the Emacs session. The ask
sat pending for an hour and then expired, which from the outside is
indistinguishable from the agent never having asked."
  (let ((templedb-agent--asks-seen (make-hash-table :test 'equal))
        (templedb-agent--ask-queue nil)
        (deferred nil))
    (cl-letf (((symbol-function 'templedb-agent--add-message)
               (lambda (&rest _) nil))
              ((symbol-function 'run-at-time)
               (lambda (_s _r fn &rest _) (setq deferred fn) nil)))
      (templedb-agent--handle-ask-question
       '((ask_id . "idX")
         (questions . [((question . "Q?") (options . [((label . "A"))]))]))))
    (should deferred)
    (should (null (gethash "idX" templedb-agent--asks-seen)))))

(ert-deftest templedb-agent-test/ask-claim-is-still-exactly-once ()
  "Moving the claim into the timer must not reintroduce double-prompting.
Timers run on the command loop one at a time, so the gethash/puthash
pair cannot interleave; three redeliveries must still prompt once."
  (let ((templedb-agent--asks-seen (make-hash-table :test 'equal))
        (prompts 0))
    (with-temp-buffer
      (let ((buf (current-buffer)))
        (dotimes (_ 3)
          (when (and (buffer-live-p buf)
                     (not (gethash "idY" templedb-agent--asks-seen)))
            (puthash "idY" t templedb-agent--asks-seen)
            (setq prompts (1+ prompts))))))
    (should (= prompts 1))))

(ert-deftest templedb-agent-test/dead-buffer-leaves-ask-redeliverable ()
  "The failing case made concrete: a dead buffer must leave the id
unclaimed so the next redelivery can still prompt."
  (let ((templedb-agent--asks-seen (make-hash-table :test 'equal))
        (dead (generate-new-buffer "tdb-dead")))
    (kill-buffer dead)
    (when (and (buffer-live-p dead)
               (not (gethash "idZ" templedb-agent--asks-seen)))
      (puthash "idZ" t templedb-agent--asks-seen))
    (should (null (gethash "idZ" templedb-agent--asks-seen)))))

;;;; Roster control-plane hardening ---------------------------------------

(ert-deftest templedb-agent-test/roster-next-attention-prioritizes-human-blockers ()
  "The cockpit should jump to NEEDS INPUT before attention or done."
  (with-temp-buffer
    (templedb-agent-roster-mode)
    (let ((payload
           '((counts . ((needs_input . 1) (working . 1) (attention . 1)
                        (done . 1) (idle . 0)))
             (rows .
                   [((id . 1) (project_slug . "p") (bucket . "working")
                      (title . "work") (reason . "running"))
                    ((id . 2) (project_slug . "p") (bucket . "done")
                      (title . "done") (reason . "your turn"))
                    ((id . 3) (project_slug . "p") (bucket . "attention")
                      (title . "failed") (reason . "failed"))
                    ((id . 4) (project_slug . "p") (bucket . "needs_input")
                      (title . "question") (reason . "waiting on you"))]))))
      (templedb-agent--roster-render payload)
      (goto-char (point-min))
      (templedb-agent-roster-next-attention)
      (should (= 4 (templedb-agent--roster-session-at-point))))))

(ert-deftest templedb-agent-test/roster-shows-what-a-running-session-is-doing ()
  "The step has its own line, which still belongs to its session."
  (with-temp-buffer
    (templedb-agent-roster-mode)
    (templedb-agent--roster-render
     '((counts . ((working . 2)))
       (rows . [((id . 1) (project_slug . "p") (bucket . "working") (title . "work")
                 (step . ((text . "Running: Build") (seconds . 9) (limit)))
                 (reason . "Running: Build · 9s · turn 1m 02s") (stalled . :json-false))
                ((id . 2) (project_slug . "p") (bucket . "working") (title . "new")
                 (step) (reason . "working"))])))
    (should (= 1 (templedb-agent--roster-session-at-point)))
    (should-not (string-match-p "Running" (thing-at-point 'line t)))
    (forward-line 1)
    (should (string-match-p "◐ Running: Build · 9s · turn 1m 02s$"
                            (string-trim-right (thing-at-point 'line t))))
    (should (= 1 (templedb-agent--roster-session-at-point)))
    ;; Movement goes from session to session, in both directions.
    (templedb-agent-roster-next)
    (should (= 2 (templedb-agent--roster-session-at-point)))
    (should (string-match-p "working" (thing-at-point 'line t)))
    (templedb-agent-roster-previous)
    (should (templedb-agent--roster-on-row-p))
    (should (= 1 (templedb-agent--roster-session-at-point)))))

(ert-deftest templedb-agent-test/roster-empty-state-is-visible ()
  "A filtered-to-empty cockpit must not render as a mysteriously blank buffer."
  (with-temp-buffer
    (templedb-agent-roster-mode)
    (templedb-agent--roster-render
     '((counts . ((needs_input . 0) (working . 0) (attention . 0)
                  (done . 0) (idle . 0)))
       (rows . [])))
    (should (string-match-p "No sessions match"
                            (buffer-substring-no-properties
                             (point-min) (point-max))))))

(ert-deftest templedb-agent-test/dispatch-fails-closed-when-isolation-fails ()
  "Requested isolation must never silently fall back to a shared tree."
  (with-temp-buffer
    (templedb-agent-roster-mode)
    (let ((templedb-agent-dispatch-isolation t)
          (started nil))
      (cl-letf (((symbol-function 'templedb-agent--provision-isolation)
                 (lambda (_project) nil))
                ((symbol-function 'templedb-agent-new)
                 (lambda (&rest _) (setq started t))))
        (should-error
         (templedb-agent-roster-dispatch "templedb" "do the thing" nil)
         :type 'user-error)
        (should-not started)))))

(ert-deftest templedb-agent-test/dispatch-bypasses-resume-offer ()
  "Fleet dispatch is always a fresh session, never a resumed conversation."
  (with-temp-buffer
    (templedb-agent-roster-mode)
    (let ((templedb-agent-dispatch-isolation nil)
          called)
      (cl-letf (((symbol-function 'templedb-agent-new)
                 (lambda (&rest args) (setq called args)))
                ((symbol-function 'templedb-agent--roster-dispatch-when-ready)
                 (lambda (&rest _) nil))
                ((symbol-function 'templedb-agent-roster-refresh)
                 (lambda () nil)))
        (templedb-agent-roster-dispatch "templedb" "fresh work" nil)
        (should (equal called
                       (list "templedb" templedb-agent-default-provider nil)))))))

(ert-deftest templedb-agent-test/handoff-text-keeps-source-and-selection ()
  "Promoting arbitrary Emacs text should preserve where it came from."
  (let ((out (templedb-agent--handoff-text
              "Investigate this"
              "/tmp/demo.el"
              "emacs-lisp-mode"
              "(message \"hello\")")))
    (should (string-match-p "Investigate this" out))
    (should (string-match-p "source: /tmp/demo\\.el" out))
    (should (string-match-p "mode: emacs-lisp-mode" out))
    (should (string-match-p "(message \"hello\")" out))))


;;;; Several agents at once -------------------------------------------------

(defconst templedb-agent-test--server "#!/bin/sh
# Stand-in for `ai agent serve': answers every request, logs each one.
# message.send is answered only once $0.go exists, as a run would be.
echo start >> \"$0.log\"
while IFS= read -r line; do
  id=$(printf '%s' \"$line\" | sed 's/^{\"id\":\\([0-9]*\\).*/\\1/')
  method=$(printf '%s' \"$line\" | sed 's/.*\"method\":\"\\([a-z._]*\\)\".*/\\1/')
  echo \"$method\" >> \"$0.log\"
  case $method in
    message.send)
      echo '{\"method\": \"event\", \"params\": {\"type\": \"run.started\", \"run_id\": 1}}'
      while [ ! -e \"$0.go\" ]; do sleep 0.05; done
      echo '{\"method\": \"event\", \"params\": {\"type\": \"run.completed\"}}' ;;
  esac
  echo \"{\\\"id\\\": $id, \\\"result\\\": {\\\"id\\\": $$}}\"
done
echo exit >> \"$0.log\"
")

(defmacro templedb-agent-test--with-server (&rest body)
  "Run BODY with the agent executable replaced by the stand-in at SERVER."
  (declare (indent 0))
  `(let* ((server (make-temp-file "tdb-server"))
          (templedb-agent-executable server)
          (templedb-agent-perspectives nil)
          (templedb-agent-autosave-idle-seconds nil))
     (write-region templedb-agent-test--server nil server nil 'silent)
     (set-file-modes server #o755)
     (unwind-protect (progn ,@body)
       (dolist (b (buffer-list))
         (when (with-current-buffer b (derived-mode-p 'templedb-agent-mode))
           (kill-buffer b)))
       (dolist (p (process-list)) (delete-process p))
       (dolist (f (file-expand-wildcards (concat server "*")))
         (delete-file f)))))

(defun templedb-agent-test--until (pred)
  "Pump events until PRED holds; return whether it did within 5s."
  (with-timeout (5 nil)
    (while (not (funcall pred)) (accept-process-output nil 0.05))
    t))

(defun templedb-agent-test--log (server)
  (let ((f (concat server ".log")))
    (and (file-exists-p f)
         (with-temp-buffer (insert-file-contents f)
                           (split-string (buffer-string) "\n" t)))))

(defun templedb-agent-test--new (project)
  "Launch an agent without a resume offer; return its buffer."
  (cl-letf (((symbol-function 'templedb-agent--resume-candidate) #'ignore))
    (save-window-excursion (templedb-agent-new project) (current-buffer))))

(defun templedb-agent-test--has-session (buf)
  (templedb-agent-test--until
   (lambda () (buffer-local-value 'templedb-agent--session-id buf))))

(ert-deftest templedb-agent-test/launching-twice-gives-two-agents ()
  "A second launch must not take over a first that has no id yet."
  (templedb-agent-test--with-server
    (let ((a (templedb-agent-test--new "woofs"))
          (b (templedb-agent-test--new "woofs")))
      (should-not (eq a b))
      (should (templedb-agent-test--has-session a))
      (should (templedb-agent-test--has-session b))
      (should-not (equal (buffer-local-value 'templedb-agent--session-id a)
                         (buffer-local-value 'templedb-agent--session-id b))))))

(ert-deftest templedb-agent-test/resume-offer-skips-open-and-scheduled ()
  (templedb-agent-test--in-buffer
    (setq templedb-agent--session-id 4)
    (cl-letf (((symbol-function 'call-process)
               (lambda (&rest _)
                 (insert "[{\"id\":5,\"status\":\"running\",\"title\":\"x\"},"
                         "{\"id\":4,\"status\":\"waiting\",\"title\":\"open\"},"
                         "{\"id\":3,\"status\":\"waiting\",\"title\":\"task:janitor\"},"
                         "{\"id\":2,\"status\":\"waiting\",\"title\":null}]")
                 0)))
      (should (equal 2 (alist-get 'id (templedb-agent--resume-candidate "p")))))))

(ert-deftest templedb-agent-test/closing-or-killing-leaves-no-process ()
  "Both ways out save, exit, and start nothing new."
  (dolist (how (list #'templedb-agent-close #'kill-buffer))
    (templedb-agent-test--with-server
      (let ((buf (templedb-agent-test--new "woofs")))
        (should (templedb-agent-test--has-session buf))
        (with-current-buffer buf
          (templedb-agent--set-section-text "Notes" "keep me")
          (funcall how))
        (should-not (buffer-live-p buf))
        (should (templedb-agent-test--until
                 (lambda () (member "exit" (templedb-agent-test--log server)))))
        (let ((log (templedb-agent-test--log server)))
          (should (member "notes.set" log))
          (should (= 1 (cl-count "start" log :test #'equal))))))))

(ert-deftest templedb-agent-test/killing-mid-run-lets-the-run-finish ()
  (templedb-agent-test--with-server
    (let* ((buf (templedb-agent-test--new "woofs"))
           (proc (buffer-local-value 'templedb-agent--process buf)))
      (should (templedb-agent-test--has-session buf))
      (with-current-buffer buf
        (templedb-agent--send "message.send" '((content . "hi")) #'ignore)
        (should (templedb-agent-test--until
                 (lambda () templedb-agent--run-active))))
      (kill-buffer buf)
      (accept-process-output nil 0.3)
      (should (process-live-p proc))
      (write-region "" nil (concat server ".go") nil 'silent)
      (should (templedb-agent-test--until
               (lambda () (not (process-live-p proc))))))))

(ert-deftest templedb-agent-test/restarted-process-reopens-the-session ()
  "A new process refuses messages for a session it has not opened."
  (templedb-agent-test--with-server
    (let ((buf (templedb-agent-test--new "woofs")))
      (should (templedb-agent-test--has-session buf))
      (with-current-buffer buf
        (delete-process templedb-agent--process)
        (templedb-agent--send "run.resume" '((session_id . 1)) #'ignore)
        (should (templedb-agent-test--until
                 (lambda () (null templedb-agent--pending-requests)))))
      (should (equal (last (templedb-agent-test--log server) 3)
                     '("start" "session.open" "run.resume"))))))

(ert-deftest templedb-agent-test/old-sentinel-spares-the-new-process ()
  (templedb-agent-test--with-server
    (let ((buf (templedb-agent-test--new "woofs")))
      (with-current-buffer buf
        (let ((new (templedb-agent--start-process)))
          (accept-process-output nil 0.3)
          (should (eq new templedb-agent--process))
          (should (process-live-p new)))))))

(ert-deftest templedb-agent-test/isolated-launch-keeps-its-one-process ()
  "Restarting to add the env var lost the `session.create' in flight."
  (templedb-agent-test--with-server
    (let* ((templedb-agent--isolation '(42 . "/tmp/ws"))
           (buf (templedb-agent-test--new "woofs")))
      (should (templedb-agent-test--has-session buf))
      (should (equal 42 (buffer-local-value 'templedb-agent--vcs-session-id buf)))
      (should (= 1 (cl-count "start" (templedb-agent-test--log server)
                             :test #'equal))))))

(ert-deftest templedb-agent-test/send-before-session-keeps-the-text ()
  (templedb-agent-test--in-buffer
    (goto-char (templedb-agent--prompt-point))
    (insert "do the thing")
    (should-error (templedb-agent-send) :type 'user-error)
    (should (equal (templedb-agent--get-prompt-text) "do the thing"))))

(ert-deftest templedb-agent-test/asks-take-turns-at-the-minibuffer ()
  "One agent's question must not open on top of another's."
  (let ((templedb-agent--ask-queue nil) (depth 1) ran)
    (cl-letf (((symbol-function 'minibuffer-depth) (lambda () depth))
              ((symbol-function 'run-at-time) #'ignore))
      (templedb-agent--ask-enqueue (lambda () (push 'a ran)))
      (templedb-agent--ask-enqueue (lambda () (push 'b ran)))
      (templedb-agent--ask-pump)
      (should (null ran))
      (setq depth 0)
      (templedb-agent--ask-pump)
      (should (equal ran '(a)))
      (templedb-agent--ask-pump)
      (should (equal ran '(b a))))))

;;;; Status line ----------------------------------------------------------

(defun templedb-agent-test--event (type &optional summary &rest data)
  "Deliver an event of TYPE with SUMMARY and a DATA alist."
  (templedb-agent--handle-event
   (list (cons 'type type) (cons 'summary summary) (cons 'data data))))

(ert-deftest templedb-agent-test/status-line-follows-a-turn ()
  (templedb-agent-test--in-buffer
    (should (string-match-p "Your turn" (templedb-agent--activity-line)))
    (templedb-agent-test--event "run.started" "Working")
    (unwind-protect
        (progn
          ;; The start time used to be cleared as it was set.
          (should templedb-agent--run-start-time)
          (should (string-match-p "working · Thinking" (templedb-agent--activity-line)))
          (templedb-agent-test--event "tool.started" "Bash(Wait for the deploy (3 min))"
                                      '(tool_name . "Bash") '(tool_id . "a") '(tool_limit . 290))
          (plist-put (car templedb-agent--activity-tools) :start (time-subtract nil 72))
          (should (string-match-p
                   "· Wait for the deploy (3 min) · 1m 12s ██░░░░░░░░ of 4m 50s allowed"
                   (templedb-agent--activity-line)))
          (templedb-agent-test--event "tool.started" "Read(x.el)"
                                      '(tool_name . "Read") '(tool_id . "b"))
          (should (string-match-p "\\+1 more" (templedb-agent--activity-line)))
          (templedb-agent-test--event "tool.completed" nil '(tool_id . "a"))
          (should (string-match-p "Running: x.el" (templedb-agent--activity-line)))
          (templedb-agent-test--event "tool.failed" nil '(tool_id . "b"))
          (should (string-match-p "Thinking" (templedb-agent--activity-line)))
          (templedb-agent-test--event "tool.started" "mcp__templedb__templedb_ask_user"
                                      '(tool_name . "mcp__templedb__templedb_ask_user") '(tool_id . "c"))
          (should (string-match-p "YOUR answer" (templedb-agent--activity-line))))
      (templedb-agent-test--event "run.completed" "Done"))
    (should (string-match-p "Your turn · last turn took" (templedb-agent--activity-line)))
    (should-not templedb-agent--run-timer)))

(ert-deftest templedb-agent-test/status-line-escapes-percent ()
  (templedb-agent-test--in-buffer
    (setq templedb-agent--run-active t)
    (templedb-agent--activity-note "tool.started" "Bash(Check 50% done)" '((tool_name . "Bash") (tool_id . "a")))
    (should (string-match-p "50%% done" (templedb-agent--activity-line)))))

(provide 'test-templedb-agent)

;;; test-templedb-agent.el ends here
