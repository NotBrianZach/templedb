;;; templedb-agent.el --- Temple Agent: native AI in Emacs -*- lexical-binding: t; -*-
;;
;; Author: Zach Abel
;; Package-Requires: ((emacs "28.1"))
;;
;;; Commentary:
;;
;; Temple Agent -- Claude Code inside Emacs, but native.
;; Uses TempleDB for memory, Org for display, JSON-lines for protocol.
;;
;; Entry point: M-x templedb-agent-new or SPC a T A n

;;; Code:

(require 'json)
(require 'org)
(require 'ewoc)
(require 'cl-lib)
(require 'filenotify)

;; Forward declaration: `templedb-agent-mode' turns the alert watcher on
;; at buffer setup, but the "Filesystem alerts" section that defines it
;; sits further down the file. Declaring the variable here keeps the
;; byte-compiler quiet without reordering the file. (No
;; `declare-function' for the mode itself — it is defined in this file,
;; so the compiler resolves the call, and declaring it as well reads as
;; a second definition.)
(defvar templedb-agent-alerts-mode)

;; Loaded on demand inside `templedb-agent--alert-desktop' because D-Bus
;; is not always present (a TTY Emacs, a build host).
(declare-function notifications-notify "notifications")

;;;; Configuration

(defgroup templedb-agent nil
  "Temple Agent: native AI in Emacs."
  :prefix "templedb-agent-"
  :group 'templedb)

(defcustom templedb-agent-executable
  (or (executable-find "templedb")
      (expand-file-name "~/templeDB/templedb")
      "templedb")
  "Path to the templedb executable."
  :type 'string
  :group 'templedb-agent)

(defcustom templedb-agent-default-provider "claude-code"
  "Default AI provider for new sessions.
`openrouter' reaches non-Claude models but has NO tools — it can
converse, not act. See `templedb-agent-new-openrouter', which picks a
model as well, rather than setting this and losing tools everywhere."
  :type '(choice (const "fake") (const "claude-code") (const "openrouter"))
  :group 'templedb-agent)

(defcustom templedb-agent-permission-mode "bypassPermissions"
  "Permission mode for Claude. Controls what tools Claude can use without asking.
- bypassPermissions: allow everything (default, no approval needed)
- acceptEdits: auto-accept file edits, ask for bash
- plan: read-only, no edits or bash allowed
- default: ask for everything (may block in pipe mode)"
  :type '(choice (const "bypassPermissions")
                 (const "acceptEdits")
                 (const "plan")
                 (const "default"))
  :group 'templedb-agent)

(defcustom templedb-agent-default-model nil
  "Default model for new sessions. nil uses Claude default."
  :type '(choice (const nil) (const "sonnet") (const "opus") (const "haiku")
                 (string :tag "Model ID"))
  :group 'templedb-agent)

;;;; Constants

(defconst templedb-agent--section-heading-regex
  "^\\* \\(Guide\\|Now\\|Goal\\|Context\\|Conversation\\|Next Prompt\\|Notes\\|Scratch\\)\\(?:\n\\|$\\)"
  "DEPRECATED. Regex for a top-level heading. Kept only for legacy callers
that haven't been migrated to text-property anchors. Prefer
`templedb-agent--find-section' / `--next-section-after' — they are
robust to user-typed content that looks like a heading.")

;;; Section anchors (Phase B: text-property-based section boundaries)
;;
;; Each top-level section heading gets a `templedb-section' text property
;; on its first character at render time. Callers look up sections by
;; property, never by regex. This is robust to user-typed `* Foo' lines
;; inside a section, to renaming, and to reordering.

(defconst templedb-agent--section-order
  '(guide now conversation goal context next-prompt
    findings decisions evidence todo open-questions
    notes scratch)
  "Fixed top-level sections in display order.
Dynamic sections (agent-created at runtime) are appended after this
list at runtime via `--dynamic-section-order'; use
`templedb-agent--all-section-ids' when you need the full live order.

Goal and Context come after the Conversation, directly above Next
Prompt: everything the next message will be sent with is on screen
while it is being written, however long the conversation is.

The three agent-writable sections (findings, todo, open-questions)
sit directly after the user's Next Prompt so their content is visible
when writing the next message but out of the way of the user's own
Notes/Scratch scratch space.")

(defvar-local templedb-agent--dynamic-section-order nil
  "Ordered list of dynamic-section anchor symbols (agent-created).
Each symbol has the form `dynamic:NAME' (interned per session).
Sections are appended in creation order and rendered after `scratch'.")

(defun templedb-agent--all-section-ids ()
  "Return the live section order: fixed then dynamic."
  (append templedb-agent--section-order
          templedb-agent--dynamic-section-order))

(defconst templedb-agent--section-titles
  '((guide          . "Guide")
    (now            . "Now")
    (goal           . "Goal")
    (context        . "Context")
    (conversation   . "Conversation")
    (next-prompt    . "Next Prompt")
    (findings       . "Findings")
    (decisions      . "Decisions")
    (evidence       . "Evidence")
    (todo           . "Todo")
    (open-questions . "Open Questions")
    (notes          . "Notes")
    (scratch        . "Scratch"))
  "Symbol → heading title mapping for FIXED sections. Dynamic
sections' titles are derived from the anchor symbol name.")

(defun templedb-agent--section-title (id)
  "Return the visible heading title for section ID.
For dynamic sections (`dynamic:NAME'), extracts NAME from the symbol."
  (or (alist-get id templedb-agent--section-titles)
      (let ((name (symbol-name id)))
        (if (string-prefix-p "dynamic:" name)
            (substring name (length "dynamic:"))
          (error "Unknown templedb-agent section id: %s" id)))))

(defun templedb-agent--dynamic-section-id (name)
  "Return the anchor symbol for dynamic section NAME (e.g. \"Blockers\")."
  (intern (concat "dynamic:" name)))

(defun templedb-agent--find-section (id)
  "Return the buffer position of the anchored section heading for ID, or nil."
  (text-property-any (point-min) (point-max) 'templedb-section id))

(defun templedb-agent--section-body-start (id)
  "Return the position where section ID's text starts, or nil.
That is past the heading and the blank line under it. Found by anchor:
the Conversation comes before Goal, Context and Next Prompt, and a
message that quotes `* Goal' would be found first by a search."
  (when-let ((start (templedb-agent--find-section id)))
    (save-excursion
      (goto-char start)
      (forward-line 1)
      (when (looking-at "\n") (forward-char 1))
      (point))))

(defun templedb-agent--section-id (title)
  "Return the id of the fixed section called TITLE."
  (car (rassoc title templedb-agent--section-titles)))

(defun templedb-agent--next-section-after (pos)
  "Return the buffer position of the nearest section heading after POS.
`point-max' if there is none. By position and not by
`templedb-agent--section-order': a buffer drawn before that order
changed keeps its old layout when this file is loaded again, and
going by the list would let one section's update delete the next."
  (or (cl-loop for id in (templedb-agent--all-section-ids)
               for spos = (templedb-agent--find-section id)
               when (and spos (> spos pos)) minimize spos)
      (point-max)))

(defun templedb-agent--section-end (id)
  "Return the buffer position just before the section that follows ID,
or `point-max' if ID is the last section (or missing)."
  (if-let ((start (templedb-agent--find-section id)))
      (templedb-agent--next-section-after start)
    (point-max)))

(defun templedb-agent--insert-section (id title)
  "Insert `* TITLE\\n' at point, tagged with `templedb-section' = ID.
The property is placed only on the first character of the heading line
and is `rear-nonsticky' so user-typed content afterwards does not
inherit the anchor. Intended for use inside `--render-buffer' only."
  (let ((start (point)))
    (insert (format "* %s\n" title))
    (add-text-properties start (1+ start)
                         `(templedb-section ,id
                           rear-nonsticky (templedb-section)))))

;;; Conversation model (Phase C: ewoc-driven rendering)
;;
;; The Conversation region between the `conversation' and `next-prompt'
;; anchors is exclusively managed by an ewoc. Each node's data is one
;; exchange plist; the pretty-printer renders it to org text. Event
;; handlers mutate the plist and call `ewoc-invalidate' on the node.
;;
;; Exchange plist shape:
;;   (:id INTEGER
;;    :user-text STRING-OR-NIL     — the user prompt
;;    :assistant-text STRING       — accumulating; "" until first delta
;;    :assistant-done BOOL         — true after run.completed
;;    :buckets ALIST               — ((\"bucket-name\" . (TOOL TOOL ...)) ...)
;;    :messages LIST               — of (:header S :body S)
;;    :suggestions LIST-OR-NIL     — list of strings; rendered as "Try next:"
;;                                    block below Assistant, clickable to
;;                                    fill * Next Prompt.
;;    :stats PLIST)                — (:tools N :failed N :started FLOAT :duration F-OR-NIL)
;;
;; Tool plist shape:
;;   (:id STRING :name STRING :input STRING :bucket STRING
;;    :status (running | done | failed)
;;    :summary STRING :output STRING-OR-NIL :duration NUM-OR-NIL)
;;
;; Rendering rule: within an exchange we always emit in a fixed order —
;; User, Buckets (in insertion order), Messages, Assistant. This gives
;; up the strict "insertion-order" interleaving of the old imperative
;; renderer, but matches how humans read the log and eliminates the
;; whole class of "insert into the wrong region" bugs by construction.

(defvar-local templedb-agent--conv-ewoc nil
  "Ewoc that owns the Conversation region.")

(defun templedb-agent--make-exchange (&rest kws)
  "Return a fresh exchange plist. Accepts :user-text keyword."
  (list :id (if templedb-agent--conv-ewoc
                (or (cl-loop for node = (ewoc-nth templedb-agent--conv-ewoc 0)
                             then (ewoc-next templedb-agent--conv-ewoc node)
                             while node
                             count 1) 0)
              0)
        :user-text (plist-get kws :user-text)
        :assistant-text ""
        :assistant-done nil
        :buckets nil
        :messages nil
        :suggestions nil
        :stats (list :tools 0 :failed 0 :started (float-time) :duration nil)))

(defun templedb-agent--last-exchange-node ()
  "Return the ewoc node of the last exchange, or nil."
  (when templedb-agent--conv-ewoc
    (ewoc-nth templedb-agent--conv-ewoc -1)))

(defun templedb-agent--mutate-last-exchange (fn)
  "Apply FN to the last exchange plist, then re-render its node.
FN is called with the plist and should mutate it in place (via
`plist-put' returning a new list, then setting it back with
`setf' on the node data)."
  (when-let ((node (templedb-agent--last-exchange-node)))
    (let ((ex (ewoc-data node)))
      (funcall fn ex)
      (setf (ewoc-data node) ex)
      (ewoc-invalidate templedb-agent--conv-ewoc node))))

;;;; Rendering helpers

(defun templedb-agent--pp-stats-badge (stats)
  "Format the ` [Nt · Xs]' badge for STATS. Empty string if 0 tools and no duration."
  (let ((tools (or (plist-get stats :tools) 0))
        (failed (or (plist-get stats :failed) 0))
        (dur (plist-get stats :duration)))
    (cond
     ((and (zerop tools) (null dur)) "")
     (dur (if (> failed 0)
              (format " [%dt/%df · %.1fs]" tools failed dur)
            (format " [%dt · %.1fs]" tools dur)))
     (t (if (> failed 0)
            (format " [%dt/%df]" tools failed)
          (format " [%dt]" tools))))))

(defun templedb-agent--pp-tool (tool)
  "Render one TOOL plist to org text at point."
  (let* ((status (plist-get tool :status))
         (status-str (upcase (symbol-name status)))
         (summary (or (plist-get tool :summary) (plist-get tool :name) "tool"))
         (dur (plist-get tool :duration))
         (heading (if dur
                      (format "**** %s %s (%.1fs)\n" status-str summary dur)
                    (format "**** %s %s\n" status-str summary))))
    (insert heading)
    (insert (format ":PROPERTIES:\n:TOOL_ID: %s\n:END:\n" (plist-get tool :id)))
    (let ((input (plist-get tool :input))
          (name (plist-get tool :name)))
      (when (and input (not (string-empty-p input)))
        (let ((lang (cond
                     ((member name '("Bash" "bash")) "shell")
                     ((member name '("Edit" "edit")) "diff")
                     (t ""))))
          (insert (format "#+begin_src %s\n%s\n#+end_src\n"
                          lang
                          (templedb-agent--truncate-output input 500))))))
    (when-let ((output (plist-get tool :output)))
      (when (not (string-empty-p output))
        (insert (format "#+begin_example\n%s\n#+end_example\n"
                        (templedb-agent--truncate-output output 1000)))))))

(defun templedb-agent--pp-exchange (ex)
  "Pretty-print exchange EX at point. Called by ewoc on invalidate."
  (let ((user-text (plist-get ex :user-text))
        (buckets (plist-get ex :buckets))
        (messages (plist-get ex :messages))
        (assistant-text (plist-get ex :assistant-text))
        (assistant-done (plist-get ex :assistant-done))
        (stats (plist-get ex :stats)))
    ;; Exchange heading
    (insert (format "** %s%s\n"
                    (templedb-agent--exchange-title (or user-text ""))
                    (templedb-agent--pp-stats-badge stats)))
    (when (and user-text (not (string-empty-p user-text)))
      (insert (format "*** User\n\n%s\n" user-text)))
    ;; Buckets (insertion order preserved in the alist)
    (dolist (bucket-pair buckets)
      (let ((name (car bucket-pair))
            (tools (cdr bucket-pair)))
        (insert (format "*** %s\n" name))
        (dolist (tool tools)
          (templedb-agent--pp-tool tool))))
    ;; Agent-side messages (mcp__templedb__templedb_ask_user etc.)
    (dolist (msg messages)
      (insert (format "*** Message: %s\n\n%s\n"
                      (plist-get msg :header)
                      (plist-get msg :body))))
    ;; Assistant text (accumulating during streaming)
    (when (or assistant-done (not (string-empty-p assistant-text)))
      (insert (format "*** Assistant\n\n%s%s\n"
                      assistant-text
                      (if assistant-done "" ""))))
    ;; Suggested next prompts (from templedb_agent_suggest_next_prompts).
    ;; Rendered as a "Try next:" list of clickable buttons; RET or mouse-1
    ;; on any line pushes that text into * Next Prompt.
    (let ((suggestions (plist-get ex :suggestions)))
      (when suggestions
        (insert "*** Try next\n\n")
        (dolist (text suggestions)
          (let ((start (point)))
            (insert "  - ")
            (insert-button
             text
             'action (lambda (btn)
                       (templedb-agent--fill-next-prompt
                        (button-get btn 'suggestion-text)))
             'suggestion-text text
             'follow-link t
             'help-echo "RET or mouse-1: fill * Next Prompt with this suggestion")
            (insert "\n")
            ;; Section membership tag so save/restore + section-of-point work.
            (add-text-properties start (point)
                                 '(templedb-entry-section "suggestions"))))
        (insert "\n")))))

;;;; Ewoc mutations (called from event handlers)

(defun templedb-agent--enter-exchange (user-text)
  "Push a new exchange (with USER-TEXT) as the last ewoc node."
  (when templedb-agent--conv-ewoc
    (ewoc-enter-last templedb-agent--conv-ewoc
                     (templedb-agent--make-exchange :user-text user-text))))

(defun templedb-agent--append-assistant-delta (text)
  "Append TEXT to the last exchange's assistant-text and re-render."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (plist-put ex :assistant-text
                (concat (plist-get ex :assistant-text) text)))))

(defun templedb-agent--mark-assistant-done ()
  "Mark the last exchange's assistant as done."
  (templedb-agent--mutate-last-exchange
   (lambda (ex) (plist-put ex :assistant-done t))))

(defun templedb-agent--add-tool (bucket-name tool)
  "Append TOOL to BUCKET-NAME in the last exchange, creating bucket if needed."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (let* ((buckets (plist-get ex :buckets))
            (pair (assoc bucket-name buckets)))
       (if pair
           (setcdr pair (append (cdr pair) (list tool)))
         (plist-put ex :buckets
                    (append buckets (list (cons bucket-name (list tool)))))))
     ;; Bump stats
     (let ((stats (plist-get ex :stats)))
       (plist-put stats :tools (1+ (or (plist-get stats :tools) 0)))))))

(defun templedb-agent--update-tool (tool-id updater)
  "Find TOOL-ID in the last exchange's buckets, mutate via UPDATER, re-render.
UPDATER is called with the tool plist and should mutate it in place."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (cl-loop for bucket in (plist-get ex :buckets)
              do (cl-loop for tool in (cdr bucket)
                          when (equal (plist-get tool :id) tool-id)
                          do (funcall updater tool))))))

(defun templedb-agent--add-message (header body)
  "Append an agent message to the last exchange."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (plist-put ex :messages
                (append (plist-get ex :messages)
                        (list (list :header header :body body)))))))

(defun templedb-agent--finalize-stats ()
  "Compute :duration on the last exchange's stats and re-render."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (let ((stats (plist-get ex :stats)))
       (plist-put stats :duration
                  (- (float-time) (or (plist-get stats :started) (float-time))))))))

(defun templedb-agent--bump-failed ()
  "Increment :failed on the last exchange's stats."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (let ((stats (plist-get ex :stats)))
       (plist-put stats :failed (1+ (or (plist-get stats :failed) 0)))))))

(defun templedb-agent--set-suggestions (suggestions)
  "Attach SUGGESTIONS (list of strings) to the last exchange and re-render."
  (templedb-agent--mutate-last-exchange
   (lambda (ex)
     (plist-put ex :suggestions (append suggestions nil)))))

(defun templedb-agent--fill-next-prompt (text)
  "Replace the * Next Prompt section body with TEXT and move point there."
  (let ((inhibit-read-only t))
    (save-excursion
      (when-let ((body (templedb-agent--section-body-start 'next-prompt)))
        (goto-char body)
        (let ((start (point))
              (end (templedb-agent--next-section-after (point))))
          (delete-region start end)
          (goto-char start)
          (insert text "\n\n"))))
    ;; Move point into the prompt so the user can edit/send right away.
    (templedb-agent-focus-prompt)
    (message "Suggestion inserted into * Next Prompt (C-c C-c to send)")))

;;; Agent-writable sections (Phase D: Findings / Todo / Open Questions +
;;; dynamic sections created by the agent at runtime).
;;
;; Each agent-writable section is owned by the agent: only the agent
;; can add/remove entries, via events. The user can pin/copy/delete via
;; commands. Data lives in buffer-local lists; renderers rewrite the
;; section body in place, bounded by the section anchors. Persistence
;; TODO: wire to DB via the same firewall as user sections
;; (`templedb-agent-save-user-sections') — for now the state lives only
;; in the running Emacs and rebuilds on session-open from event replay.
;;
;; Entry plists:
;;   Finding: (:id :text :refs :timestamp)     — refs is optional list of strings
;;   Todo:    (:id :text :priority :done :timestamp)   — priority: nil|'low|'medium|'high
;;   Question:(:id :text :answered :answer :timestamp)
;;   Dynamic: (:id :text :timestamp)           — free-form
;;
;; New events dispatched via `--handle-event' (Python MCP-tool side is
;; a follow-up; for now user or tests trigger these via emacsclient):
;;   agent.section.finding.add    {id, text, refs}
;;   agent.section.finding.remove {id}
;;   agent.section.todo.add       {id, text, priority}
;;   agent.section.todo.done      {id}
;;   agent.section.todo.remove    {id}
;;   agent.section.question.add   {id, text}
;;   agent.section.question.answered {id, answer}
;;   agent.section.question.remove {id}
;;   agent.section.dynamic.write  {section, id, text, mode?}
;;   agent.exchange.suggestions.write {suggestions: [string, ...]}
;;                                (attaches "Try next" block to current exchange)
;;                                mode: 'append (default) | 'replace
;;   agent.section.dynamic.remove {section, id?}

(defvar-local templedb-agent--findings nil "List of finding plists (newest last).")
(defvar-local templedb-agent--decisions nil "List of decision plists (newest last).")
(defvar-local templedb-agent--evidence nil "List of evidence plists (newest last).")
(defvar-local templedb-agent--todos nil "List of todo plists (newest last).")
(defvar-local templedb-agent--open-questions nil "List of question plists (newest last).")
(defvar-local templedb-agent--dynamic-sections nil
  "Alist of (SECTION-NAME . LIST-OF-ENTRIES) for agent-created sections.
SECTION-NAME is a string; entries are plists with :id :text :timestamp.")

(defun templedb-agent--modeline-section-badge ()
  "Return a compact badge for durable agent-owned state."
  (let* ((findings (length templedb-agent--findings))
         (decisions (cl-count-if
                     (lambda (d)
                       (not (eq (plist-get d :status) 'superseded)))
                     templedb-agent--decisions))
         (evidence (cl-count-if
                    (lambda (e)
                      (not (eq (plist-get e :active) :json-false)))
                    templedb-agent--evidence))
         (todos-open (cl-count-if-not (lambda (td) (plist-get td :done))
                                      templedb-agent--todos))
         (qs-open (cl-count-if-not (lambda (q) (plist-get q :answered))
                                   templedb-agent--open-questions))
         (dyns (length templedb-agent--dynamic-section-order))
         (parts (delq nil
                      (list (when (> findings 0)  (format "F:%d" findings))
                            (when (> decisions 0) (format "Dc:%d" decisions))
                            (when (> evidence 0)  (format "E:%d" evidence))
                            (when (> todos-open 0) (format "T:%d" todos-open))
                            (when (> qs-open 0)    (format "Q:%d" qs-open))
                            (when (> dyns 0)       (format "Dy:%d" dyns))))))
    (if parts (concat " [" (mapconcat #'identity parts " ") "]") "")))

;;;; Renderers for the fixed agent sections
;;
;; Each --pp-* renderer stamps `templedb-entry-id' and
;; `templedb-entry-section' text properties on the whole line for the
;; entry it renders, so `templedb-agent-entry-at-point' can identify
;; which entry the user is on without regex-matching text (which would
;; be brittle to text-property font-lock and org-fold decorations).

(defun templedb-agent--pp-stamped (section entry-id line)
  "Insert LINE at point with templedb-entry-{id,section} text props."
  (let ((start (point)))
    (insert line)
    (add-text-properties start (point)
                         `(templedb-entry-id ,entry-id
                           templedb-entry-section ,section))))

(defun templedb-agent--pp-finding (f)
  "Render one finding entry F at point."
  (let ((start (point)))
    (templedb-agent--pp-stamped
     "findings" (plist-get f :id)
     (format "- %s%s\n"
             (plist-get f :text)
             (if-let ((refs (plist-get f :refs)))
                 (format " (refs: %s)" (mapconcat #'identity refs ", "))
               "")))
    (add-text-properties start (point)
                         `(templedb-entry-id ,(plist-get f :id)
                           templedb-entry-section "findings"))))

(defun templedb-agent--pp-decision (d)
  "Render one decision entry D at point."
  (let* ((superseded (eq (plist-get d :status) 'superseded))
         (alts (plist-get d :alternatives))
         (reason (plist-get d :supersede-reason))
         (replacement (plist-get d :replacement)))
    (templedb-agent--pp-stamped
     "decisions" (plist-get d :id)
     (format "- %s%s%s%s\n"
             (if superseded "[SUPERSEDED] " "")
             (plist-get d :text)
             (if-let ((r (plist-get d :rationale))) (format " — %s" r) "")
             (concat
              (if alts (format " (alternatives: %s)" (mapconcat #'identity alts ", ")) "")
              (if reason (format " — changed: %s" reason) "")
              (if replacement (format " → %s" replacement) ""))))))

(defun templedb-agent--pp-evidence (e)
  "Render one evidence entry E at point."
  (let* ((active (not (eq (plist-get e :active) :json-false)))
         (supports (plist-get e :supports))
         (refs (plist-get e :refs))
         (strength (plist-get e :strength))
         (reason (plist-get e :retract-reason)))
    (templedb-agent--pp-stamped
     "evidence" (plist-get e :id)
     (format "- %s%s%s%s%s\n"
             (if active "" "[RETRACTED] ")
             (plist-get e :text)
             (if supports (format " ⇒ %s" supports) "")
             (if strength (format " ~%s~" strength) "")
             (concat
              (if refs (format " (refs: %s)" (mapconcat #'identity refs ", ")) "")
              (if reason (format " — retracted: %s" reason) ""))))))

(defun templedb-agent--pp-todo (todo)
  "Render one todo entry TODO at point."
  (let ((done (plist-get todo :done))
        (prio (plist-get todo :priority))
        (start (point)))
    (templedb-agent--pp-stamped
     "todo" (plist-get todo :id)
     (format "- [%s] %s%s\n"
             (if done "X" " ")
             (plist-get todo :text)
             (if prio (format " ~%s~" prio) "")))
    (add-text-properties start (point)
                         `(templedb-entry-id ,(plist-get todo :id)
                           templedb-entry-section "todo"))))

(defun templedb-agent--pp-question (q)
  "Render one open-question entry Q at point."
  (let ((answered (plist-get q :answered))
        (answer (plist-get q :answer))
        (start (point)))
    (templedb-agent--pp-stamped
     "open-questions" (plist-get q :id)
     (format "- %s %s%s\n"
             (if answered "[✓]" "[?]")
             (plist-get q :text)
             (if (and answered answer) (format " → %s" answer) "")))
    (add-text-properties start (point)
                         `(templedb-entry-id ,(plist-get q :id)
                           templedb-entry-section "open-questions"))))

(defun templedb-agent--pp-dynamic-entry-for (section-name)
  "Return a renderer closure that stamps entries with SECTION-NAME."
  (let ((full-section (format "dynamic:%s" section-name)))
    (lambda (e)
      (let ((start (point)))
        (templedb-agent--pp-stamped
         full-section (plist-get e :id)
         (format "- %s\n" (plist-get e :text)))
        (add-text-properties start (point)
                             `(templedb-entry-id ,(plist-get e :id)
                               templedb-entry-section ,full-section))))))

(defun templedb-agent--pp-dynamic-entry (e)
  "Fallback renderer if no section-name is threaded through — stamps
without a section id. Prefer `--pp-dynamic-entry-for'."
  (let ((start (point)))
    (templedb-agent--pp-stamped
     nil (plist-get e :id)
     (format "- %s\n" (plist-get e :text)))
    (add-text-properties start (point)
                         `(templedb-entry-id ,(plist-get e :id)
                           templedb-entry-section nil))))

(defface templedb-agent--fresh-write
  '((((background dark))  :background "#2a3550")
    (((background light)) :background "#e0eaff"))
  "Face for the fade overlay on newly-written entries."
  :group 'templedb-agent)

(defvar-local templedb-agent--previous-entry-ids nil
  "Alist of (section-id . (id id ...)) tracking which entries were
rendered on the previous --rerender-section call. Used to detect
which entries are newly-written and deserve a fade overlay.")

(defcustom templedb-agent-fresh-write-duration 3.0
  "Seconds a highlight-on-write overlay stays visible before removal."
  :type 'number
  :group 'templedb-agent)

(defun templedb-agent--highlight-fresh (section-id fresh-ids)
  "Overlay newly-written entries in SECTION-ID with a temporary face.
FRESH-IDS is the list of entry-ids that were not present in the
previous render of this section. Overlays auto-remove after
`templedb-agent-fresh-write-duration' seconds."
  (when (and fresh-ids
             (templedb-agent--find-section section-id))
    (save-excursion
      (goto-char (templedb-agent--find-section section-id))
      (let ((section-end (templedb-agent--section-end section-id)))
        (dolist (eid fresh-ids)
          (let ((pos (text-property-any (point) section-end
                                        'templedb-entry-id eid)))
            (when pos
              (let* ((line-start pos)
                     (line-end (save-excursion
                                 (goto-char pos)
                                 (line-end-position)))
                     (ov (make-overlay line-start (1+ line-end))))
                (overlay-put ov 'face 'templedb-agent--fresh-write)
                (overlay-put ov 'templedb-fresh-write t)
                (run-at-time templedb-agent-fresh-write-duration nil
                             (lambda () (when (overlay-buffer ov)
                                          (delete-overlay ov))))))))))))

(defun templedb-agent--rerender-section (id renderer entries)
  "Rewrite the body of section ID by running RENDERER on each of ENTRIES.
The heading line itself is preserved. Everything from the line after
the heading up to (but not including) the next section anchor is
replaced. RENDERER is called at point for each entry.

Also detects which entries are newly-added (weren't in the previous
render) and applies a fading highlight overlay so the user notices
when the agent has written new state into the section."
  (when-let ((start (templedb-agent--find-section id)))
    (let* ((current-ids (mapcar (lambda (e) (plist-get e :id)) entries))
           (prev-pair (assoc id templedb-agent--previous-entry-ids))
           (first-render (null prev-pair))
           (prev-ids (cdr prev-pair))
           (fresh-ids (cl-set-difference current-ids prev-ids :test #'equal)))
      (save-excursion
        (goto-char start)
        (forward-line 1)                  ; past heading
        (let ((body-start (point))
              (body-end (templedb-agent--section-end id))
              (inhibit-read-only t))
          (delete-region body-start body-end)
          (goto-char body-start)
          (insert "\n")                   ; blank line under heading
          (if entries
              (dolist (e entries) (funcall renderer e))
            (insert "(none)\n"))
          (insert "\n")))
      ;; Highlight-on-write: skip on the very first render of this
      ;; section in this buffer session — otherwise reopening a
      ;; session with existing entries flashes every entry at once
      ;; (there's no "new" state, we just don't have prior state
      ;; recorded yet). Real fresh writes on subsequent renders
      ;; still flash normally.
      (unless first-render
        (templedb-agent--highlight-fresh id fresh-ids))
      ;; Remember what we just rendered so the NEXT rerender can diff.
      (if prev-pair
          (setcdr prev-pair current-ids)
        (push (cons id current-ids) templedb-agent--previous-entry-ids)))))

(defun templedb-agent--rerender-findings ()
  (templedb-agent--rerender-section
   'findings #'templedb-agent--pp-finding templedb-agent--findings))

(defun templedb-agent--rerender-decisions ()
  (templedb-agent--rerender-section
   'decisions #'templedb-agent--pp-decision templedb-agent--decisions))

(defun templedb-agent--rerender-evidence ()
  (templedb-agent--rerender-section
   'evidence #'templedb-agent--pp-evidence templedb-agent--evidence))

(defun templedb-agent--rerender-todos ()
  (templedb-agent--rerender-section
   'todo #'templedb-agent--pp-todo templedb-agent--todos))

(defun templedb-agent--rerender-questions ()
  (templedb-agent--rerender-section
   'open-questions #'templedb-agent--pp-question
   templedb-agent--open-questions))

(defun templedb-agent--rerender-dynamic (name)
  "Rerender the dynamic section NAME (a string)."
  (let ((id (templedb-agent--dynamic-section-id name)))
    (templedb-agent--rerender-section
     id (templedb-agent--pp-dynamic-entry-for name)
     (cdr (assoc name templedb-agent--dynamic-sections)))))

;;;; Mutations on agent-writable sections

(defun templedb-agent--section-add-entry (place-symbol entry rerender-fn)
  "Append ENTRY to the list held in the buffer-local PLACE-SYMBOL,
then invoke RERENDER-FN."
  (set place-symbol (append (symbol-value place-symbol) (list entry)))
  (funcall rerender-fn))

(defun templedb-agent--section-remove-entry (place-symbol id rerender-fn)
  "Drop the first entry with matching :id from PLACE-SYMBOL, then rerender."
  (set place-symbol
       (cl-remove-if (lambda (e) (equal id (plist-get e :id)))
                     (symbol-value place-symbol)))
  (funcall rerender-fn))

(defun templedb-agent--section-update-entry (place-symbol id updater rerender-fn)
  "Find entry with :id = ID in PLACE-SYMBOL, mutate via UPDATER, rerender."
  (dolist (e (symbol-value place-symbol))
    (when (equal id (plist-get e :id))
      (funcall updater e)))
  (funcall rerender-fn))

;;;; Dynamic sections

(defun templedb-agent--ensure-dynamic-section (name)
  "Create the dynamic section NAME if it doesn't exist. Idempotent.
Appends the section to the buffer after all other sections."
  (let ((id (templedb-agent--dynamic-section-id name)))
    (unless (templedb-agent--find-section id)
      (save-excursion
        (goto-char (point-max))
        ;; Ensure exactly two blank lines from previous section content.
        (unless (bolp) (insert "\n"))
        (let ((inhibit-read-only t))
          (templedb-agent--insert-section id name)
          (insert "\n")))
      (setq templedb-agent--dynamic-section-order
            (append templedb-agent--dynamic-section-order (list id)))
      (unless (assoc name templedb-agent--dynamic-sections)
        (setq templedb-agent--dynamic-sections
              (append templedb-agent--dynamic-sections
                      (list (cons name nil))))))))

(defun templedb-agent--dynamic-add-entry (name entry)
  "Append ENTRY to dynamic section NAME (creates if missing)."
  (templedb-agent--ensure-dynamic-section name)
  (let ((pair (assoc name templedb-agent--dynamic-sections)))
    (setcdr pair (append (cdr pair) (list entry))))
  (templedb-agent--rerender-dynamic name))

(defun templedb-agent--dynamic-replace (name entries)
  "Replace all entries in dynamic section NAME."
  (templedb-agent--ensure-dynamic-section name)
  (let ((pair (assoc name templedb-agent--dynamic-sections)))
    (setcdr pair entries))
  (templedb-agent--rerender-dynamic name))

(defun templedb-agent--dynamic-remove-entry (name id)
  "Remove entry with :id = ID from dynamic section NAME."
  (when-let ((pair (assoc name templedb-agent--dynamic-sections)))
    (setcdr pair (cl-remove-if (lambda (e) (equal id (plist-get e :id)))
                               (cdr pair)))
    (templedb-agent--rerender-dynamic name)))

;;;; Reverse channel — user edits to agent-owned state
;;
;; Every agent-written entry in Findings / Todo / Open Questions /
;; dynamic:* has `templedb-entry-id' and `templedb-entry-section' text
;; properties stamped on its line by the --pp-* renderers. The user
;; can invoke `templedb-agent-remove-entry-at-point' (bound to `C-c u'
;; in `templedb-agent-mode-map') to delete the entry AND notify the
;; agent via a `user.section_edited' JSON-RPC call. The Python side
;; logs the edit to `agent_user_edits' and prepends a compact digest
;; to the next `message.send' content so the model sees what changed.

(defun templedb-agent-entry-at-point ()
  "Return (SECTION ENTRY-ID ENTRY-PLIST) for the agent-owned entry at
point, or nil if not on one. SECTION is the string used by the DB
side (e.g. \"findings\", \"todo\", \"dynamic:Blockers\")."
  (when-let* ((section (get-text-property (point) 'templedb-entry-section))
              (entry-id (get-text-property (point) 'templedb-entry-id)))
    (let* ((list-var (pcase section
                       ("findings" templedb-agent--findings)
                       ("decisions" templedb-agent--decisions)
                       ("evidence" templedb-agent--evidence)
                       ("todo" templedb-agent--todos)
                       ("open-questions" templedb-agent--open-questions)
                       (_ (when (string-prefix-p "dynamic:" section)
                            (cdr (assoc (substring section 8)
                                        templedb-agent--dynamic-sections))))))
           (entry (cl-find-if
                   (lambda (e) (equal entry-id (plist-get e :id)))
                   list-var)))
      (list section entry-id entry))))

(defun templedb-agent--remove-entry-from-state (section entry-id)
  "Drop the entry from its local list (buffer-local state only —
does NOT notify the agent or persist to DB; callers do that)."
  (pcase section
    ("findings"
     (setq templedb-agent--findings
           (cl-remove-if (lambda (e) (equal entry-id (plist-get e :id)))
                         templedb-agent--findings))
     (templedb-agent--rerender-findings))
    ("decisions"
     (setq templedb-agent--decisions
           (cl-remove-if (lambda (e) (equal entry-id (plist-get e :id)))
                         templedb-agent--decisions))
     (templedb-agent--rerender-decisions))
    ("evidence"
     (setq templedb-agent--evidence
           (cl-remove-if (lambda (e) (equal entry-id (plist-get e :id)))
                         templedb-agent--evidence))
     (templedb-agent--rerender-evidence))
    ("todo"
     (setq templedb-agent--todos
           (cl-remove-if (lambda (e) (equal entry-id (plist-get e :id)))
                         templedb-agent--todos))
     (templedb-agent--rerender-todos))
    ("open-questions"
     (setq templedb-agent--open-questions
           (cl-remove-if (lambda (e) (equal entry-id (plist-get e :id)))
                         templedb-agent--open-questions))
     (templedb-agent--rerender-questions))
    (_
     (when (string-prefix-p "dynamic:" section)
       (let ((name (substring section 8)))
         (templedb-agent--dynamic-remove-entry name entry-id))))))

(defun templedb-agent-remove-entry-at-point ()
  "Remove the agent-owned entry the cursor is on and notify the agent.

Works on any entry in the fixed agent sections (Findings, Decisions,
Evidence, Todo, Open Questions) or any dynamic:* section. The removal is:
  1. dropped from buffer-local state and re-rendered,
  2. sent to the agent service as `user.section_edited', which
  3. persists the removal to `agent_session_sections' and
  4. logs an audit row to `agent_user_edits'.

On the agent's next turn, `message.send' prepends a system note:
`user removed findings[f123] — was: \"...\"' so the model knows
its state was mutated."
  (interactive)
  (let ((info (templedb-agent-entry-at-point)))
    (unless info
      (user-error "Point is not on an agent-owned entry"))
    (let* ((section (nth 0 info))
           (entry-id (nth 1 info))
           (entry (nth 2 info))
           (before (when entry
                     `((text     . ,(or (plist-get entry :text) ""))
                       (priority . ,(when-let ((p (plist-get entry :priority)))
                                      (symbol-name p)))
                       (answered . ,(plist-get entry :answered))
                       (answer   . ,(plist-get entry :answer))
                       (refs     . ,(or (plist-get entry :refs) []))))))
      (templedb-agent--remove-entry-from-state section entry-id)
      (when templedb-agent--session-id
        (templedb-agent--send
         "user.section_edited"
         `((session_id . ,templedb-agent--session-id)
           (section    . ,section)
           (entry_id   . ,entry-id)
           (action     . "removed")
           (before     . ,before))
         (lambda (_result) nil)))
      (message "Removed %s[%s]; agent will be notified next turn."
               section entry-id))))

;;;; State

(defvar-local templedb-agent--session-id nil "Current session ID.")
(defvar-local templedb-agent--run-id nil "Current run ID.")
(defvar-local templedb-agent--status "created" "Current session status.")
(defvar-local templedb-agent--project nil "Primary project slug.")
(defvar-local templedb-agent--session-title nil
  "The session's title — what the roster and `fleet' show for this id.
Server-side it is the first 80 characters of the first user message;
`templedb-agent-send' derives the same string locally so the buffer name
stops saying just `#357' the moment the session has something to do.")
(defvar-local templedb-agent--buffer-name-pinned nil
  "Non-nil if session state must not rewrite this buffer's name.
Set in the overseer buffer, which other code finds by exact name.")
(defvar-local templedb-agent--perspective nil
  "Spacemacs layout (persp-mode perspective) this buffer was claimed by.")
(defvar-local templedb-agent--projects nil "List of project slugs in context.")
(defvar-local templedb-agent--context-config nil
  "Context config per project. Alist of (slug . items-alist).")
(defvar-local templedb-agent--project-stats nil
  "Cached project stats. Alist of (slug . plist) with :files :commits :envs.")
(defvar-local templedb-agent--provider nil "Provider name.")
(defvar-local templedb-agent--model nil
  "Model id for this session, or nil for the provider's default.
Buffer-local rather than read from `templedb-agent-default-model' at
send time, so that one openrouter buffer on a cheap model and another on
an expensive one can coexist — which is the main thing anyone wants a
470-model provider for.")
(defvar-local templedb-agent--process nil "Agent serve process.")
(defvar-local templedb-agent--stderr-buffer nil
  "Hidden buffer holding this agent process's stderr.")
(defvar-local templedb-agent--run-active nil
  "Non-nil while this buffer's own process is executing a run.
Unlike `templedb-agent--status', never set from the DB, which can say
\"running\" about a run some other process owns.")
(defvar-local templedb-agent--closing nil
  "Non-nil once the user asked to close the session, run or no run.")
(defvar-local templedb-agent--request-id 0 "Request ID counter.")
(defvar-local templedb-agent--pending-requests nil "Pending (id . callback) alist.")
(defvar-local templedb-agent--partial-line "" "Incomplete JSON line.")
(defvar-local templedb-agent--streaming-text "" "Accumulated streaming text.")
(defvar-local templedb-agent--streaming-marker nil "Streaming insert marker.")
(defvar-local templedb-agent--now-text "" "Now section text.")
(defvar-local templedb-agent--run-timer nil "Timer for elapsed time display.")
(defvar-local templedb-agent--run-start-time nil "Start time of current run.")
(defvar-local templedb-agent--last-run-seconds nil
  "How long the last run in this buffer took, or nil.")
(defvar-local templedb-agent--activity-phase 'thinking
  "What the agent does between tools: `thinking' or `writing'.")
(defvar-local templedb-agent--activity-since nil
  "When `templedb-agent--activity-phase' began.")
(defvar-local templedb-agent--activity-tools nil
  "Tools running now, oldest first: plists of :id :name :label :start :limit.")
(defvar-local templedb-agent--selected-files nil
  "Alist of (slug . list-of-file-paths) for selected files context.")
(defvar-local templedb-agent--vcs-session-id nil
  "Integer id of the `vcs_sessions' row this agent stages into, if isolated.
Exported into the serve process so the agent's own shells inherit it —
see `templedb-agent--provision-isolation'.")
(defvar-local templedb-agent--workspace nil
  "Edit workspace this agent works in, if isolated.
Passed as the context `cwd', which `_resolve_cwd' honours ahead of the
project's repo path.")

;;;; Process management

(defun templedb-agent--start-process ()
  "Start the agent serve process."
  (when (and templedb-agent--process (process-live-p templedb-agent--process))
    (delete-process templedb-agent--process))
  ;; Replies owed by the old process will never come.
  (setq templedb-agent--pending-requests nil
        templedb-agent--partial-line ""
        templedb-agent--run-active nil)
  (when (buffer-live-p templedb-agent--stderr-buffer)
    (kill-buffer templedb-agent--stderr-buffer))
  (let ((process-environment
         (append '("PYTHONDONTWRITEBYTECODE=1")
                 ;; Must be on the serve process: the agent's Bash calls are
                 ;; grandchildren of it, and each one gets a fresh shell with
                 ;; a fresh session-leader PID. Without an inherited id they
                 ;; would each open their own implicit session, which is how
                 ;; `vcs add' in one call and `vcs commit' in the next end up
                 ;; staging into different sessions.
                 (when templedb-agent--vcs-session-id
                   (list (format "TEMPLEDB_SESSION_ID=%d"
                                 templedb-agent--vcs-session-id)))
                 process-environment))
        (buf (current-buffer))
        ;; One per agent: a shared buffer reported whichever agent failed
        ;; first as the reason every later one ended.
        (stderr-buf (generate-new-buffer " *temple-agent-stderr*")))
    (setq templedb-agent--stderr-buffer stderr-buf)
    (setq templedb-agent--process
          (make-process
           :name (format "temple-agent-%s" (or templedb-agent--session-id "new"))
           :buffer (generate-new-buffer " *temple-agent-proc*")
           :command (list templedb-agent-executable "ai" "agent" "serve" "--stdio")
           :connection-type 'pipe
           :noquery t
           :stderr stderr-buf
           :filter (lambda (proc output)
                     (templedb-agent--process-filter buf proc output))
           :sentinel (lambda (proc event)
                       (templedb-agent--process-sentinel buf proc event))))
    (process-put templedb-agent--process 'stderr-buffer stderr-buf)
    (when-let ((pipe (get-buffer-process stderr-buf)))
      (set-process-query-on-exit-flag pipe nil)))
  templedb-agent--process)

(defun templedb-agent--linger-filter (proc output)
  "Read OUTPUT from PROC, whose buffer was killed mid-run.
Close PROC's stdin, which makes it exit, once the run has finished."
  (let* ((lines (split-string (concat (process-get proc 'partial) output) "\n"))
         (linger (process-get proc 'linger)))
    (process-put proc 'partial (car (last lines)))
    (dolist (line (butlast lines))
      (cond
       ((and (consp linger) (string-match "\\`{\"id\": \\([0-9]+\\)" line))
        (setq linger (or (delete (string-to-number (match-string 1 line)) linger)
                         'done)))
       ((and (eq linger t)
             (string-match-p "\\`{\"method\": \"event\"" line)
             (string-match-p
              "\"type\": \"run\\.\\(completed\\|failed\\|interrupted\\)\"" line))
        (setq linger 'done))))
    (process-put proc 'linger linger)
    (when (and (eq linger 'done) (process-live-p proc))
      (process-send-eof proc))))

(defun templedb-agent--process-filter (agent-buf proc output)
  "Handle output from the agent process, parsing JSON lines."
  (if (not (buffer-live-p agent-buf))
      (when (process-get proc 'linger)
        (templedb-agent--linger-filter proc output))
    (with-current-buffer agent-buf
      (setq templedb-agent--partial-line
            (concat templedb-agent--partial-line output))
      (let ((lines (split-string templedb-agent--partial-line "\n")))
        (setq templedb-agent--partial-line (car (last lines)))
        (dolist (line (butlast lines))
          (let ((trimmed (string-trim line)))
            (when (and (not (string-empty-p trimmed))
                       (eq (aref trimmed 0) ?\{))
              (condition-case err
                  (let ((msg (json-read-from-string trimmed)))
                    (templedb-agent--handle-message msg))
                (error
                 (message "Temple Agent: JSON parse error: %s" err))))))))))

(defun templedb-agent--process-sentinel (agent-buf proc event)
  "Handle exit of PROC, the process AGENT-BUF started.
Ignored for the buffer's state unless PROC is still its current process:
sentinels run late, and a replaced process's exit used to clear the
handle on its replacement, orphaning it."
  (unless (process-live-p proc)
    (when (buffer-live-p (process-buffer proc))
      (kill-buffer (process-buffer proc)))
    (if (not (buffer-live-p agent-buf))
        (let ((sb (process-get proc 'stderr-buffer)))
          (when (buffer-live-p sb) (kill-buffer sb)))
      (with-current-buffer agent-buf
        (when (eq proc templedb-agent--process)
          (setq templedb-agent--process nil
                templedb-agent--pending-requests nil
                templedb-agent--run-active nil)
          (templedb-agent--stop-timer)
          (let ((stderr (when (buffer-live-p templedb-agent--stderr-buffer)
                          (with-current-buffer templedb-agent--stderr-buffer
                            (string-trim (buffer-string))))))
            (templedb-agent--set-now
             (if (and stderr (not (string-empty-p stderr)))
                 (format "Process ended: %s"
                         (car (last (split-string stderr "\n"))))
               (format "Process ended (%s)" (string-trim event))))
            (templedb-agent--set-status "interrupted")))))))

(defun templedb-agent--send (method params &optional callback)
  "Send a JSON-lines request to the agent process."
  (unless (and templedb-agent--process (process-live-p templedb-agent--process))
    (templedb-agent--start-process)
    ;; A new process has not opened this session, and refuses messages for
    ;; one it has not opened ("No provider for session N").
    (when (and templedb-agent--session-id
               (not (member method '("session.open" "session.create"))))
      (templedb-agent--send
       "session.open" `((session_id . ,templedb-agent--session-id)))))
  (cl-incf templedb-agent--request-id)
  (let ((id templedb-agent--request-id)
        (request `((id . ,templedb-agent--request-id)
                   (method . ,method)
                   (params . ,params))))
    (when callback
      (push (cons id callback) templedb-agent--pending-requests))
    (process-send-string templedb-agent--process (concat (json-encode request) "\n"))
    id))

;;;; Message handling

(defun templedb-agent--handle-message (msg)
  "Handle a parsed JSON message from the agent process."
  (let ((id (alist-get 'id msg))
        (method (alist-get 'method msg))
        (result (alist-get 'result msg))
        (error-msg (alist-get 'error msg)))
    (cond
     (id
      (let ((callback (alist-get id templedb-agent--pending-requests)))
        (setq templedb-agent--pending-requests
              (assq-delete-all id templedb-agent--pending-requests))
        (when callback
          (if error-msg
              (progn
                (message "Temple Agent error: %s" error-msg)
                (templedb-agent--set-now (format "Error: %s" error-msg)))
            (funcall callback result)))))
     ((equal method "event")
      (templedb-agent--handle-event (alist-get 'params msg))))))

(defun templedb-agent--handle-event (event)
  "Handle a streaming event from the agent."
  (let ((type (alist-get 'type event))
        (summary (alist-get 'summary event))
        (data (alist-get 'data event)))
    (pcase type
      ("run.started" (setq templedb-agent--run-active t))
      ((or "run.completed" "run.failed" "run.interrupted")
       (setq templedb-agent--run-active nil)))
    (templedb-agent--activity-note type summary data)
    (pcase type
      ("run.started"
       (setq templedb-agent--run-id (alist-get 'run_id event))
       (templedb-agent--set-now (or summary "Working..."))
       (templedb-agent--set-status "running")
       (templedb-agent--start-timer))
      ("run.completed"
       (templedb-agent--stop-timer)
       (templedb-agent--set-now (or summary "Ready"))
       (templedb-agent--set-status "waiting")
       (templedb-agent--mark-assistant-done)
       (templedb-agent--finalize-stats)
       (templedb-agent--notify-if-hidden "Run completed"))
      ("run.failed"
       (templedb-agent--stop-timer)
       (templedb-agent--set-now (format "Failed: %s" (or summary "unknown error")))
       (templedb-agent--set-status "failed")
       (templedb-agent--mark-assistant-done)
       (templedb-agent--finalize-stats)
       (templedb-agent--notify-if-hidden "Run failed"))
      ("run.interrupted"
       (templedb-agent--stop-timer)
       (templedb-agent--set-now "Interrupted")
       (templedb-agent--set-status "interrupted")
       (templedb-agent--mark-assistant-done)
       (templedb-agent--finalize-stats))
      ("assistant.started"
       (templedb-agent--set-now "Generating response..."))
      ("assistant.delta"
       (when-let ((text (alist-get 'text data)))
         (templedb-agent--append-assistant-delta text)
         (templedb-agent--auto-scroll)))
      ("assistant.completed"
       (templedb-agent--set-now "Response complete"))
      ("tool.started"
       (templedb-agent--set-now (or summary "Running tool..."))
       (let* ((tool-name (alist-get 'tool_name data))
              (tool-id (or (alist-get 'tool_id data) (format "t%d" (random 100000))))
              (tool-input (alist-get 'tool_input data))
              (bucket (templedb-agent--tool-bucket-name data))
              (tool (list :id tool-id :name tool-name :input (or tool-input "")
                          :bucket bucket :status 'running
                          :summary (or summary tool-name "tool")
                          :output nil :duration nil)))
         (templedb-agent--add-tool bucket tool)
         (templedb-agent--auto-scroll)))
      ("tool.completed"
       (let ((tool-id (alist-get 'tool_id data))
             (output (alist-get 'tool_output data))
             (duration (alist-get 'duration data)))
         (templedb-agent--update-tool
          tool-id
          (lambda (tool)
            (plist-put tool :status 'done)
            (plist-put tool :output output)
            (plist-put tool :duration duration)
            (when summary (plist-put tool :summary summary))))))
      ("tool.failed"
       (templedb-agent--bump-failed)
       (let ((tool-id (alist-get 'tool_id data))
             (output (alist-get 'tool_output data))
             (duration (alist-get 'duration data)))
         (templedb-agent--update-tool
          tool-id
          (lambda (tool)
            (plist-put tool :status 'failed)
            (plist-put tool :output output)
            (plist-put tool :duration duration)
            (when summary (plist-put tool :summary summary))))))
      ("provider.rate_limited"
       (templedb-agent--set-now "Rate limited. Waiting..."))
      ("provider.login_required"
       (templedb-agent--stop-timer)
       (templedb-agent--set-now "Login required. Run: claude auth login")
       (templedb-agent--set-status "login_required")
       (templedb-agent--mark-assistant-done)
       (templedb-agent--finalize-stats)
       (message "Temple Agent: Not logged in. Run 'claude auth login' in a terminal, then retry.")
       (templedb-agent--notify-if-hidden "Login required"))
      ("service.recovered"
       (message "Temple Agent: %s" (or summary "Sessions recovered")))
      ("agent.ask.question"
       (templedb-agent--handle-ask-question data))
      ("agent.message"
       (templedb-agent--handle-agent-message data))
      ;; Agent-writable sections (Phase D)
      ("agent.section.finding.add"
       (templedb-agent--section-add-entry
        'templedb-agent--findings
        (list :id (alist-get 'id data)
              :text (alist-get 'text data)
              :refs (append (alist-get 'refs data) nil)
              :timestamp (format-time-string "%FT%T"))
        #'templedb-agent--rerender-findings))
      ("agent.section.finding.remove"
       (templedb-agent--section-remove-entry
        'templedb-agent--findings (alist-get 'id data)
        #'templedb-agent--rerender-findings))
      ("agent.section.decision.add"
       (templedb-agent--section-add-entry
        'templedb-agent--decisions
        (list :id (alist-get 'id data)
              :text (alist-get 'text data)
              :rationale (alist-get 'rationale data)
              :alternatives (append (alist-get 'alternatives data) nil)
              :status 'active
              :timestamp (format-time-string "%FT%T"))
        #'templedb-agent--rerender-decisions))
      ("agent.section.decision.supersede"
       (templedb-agent--section-update-entry
        'templedb-agent--decisions (alist-get 'id data)
        (lambda (d)
          (plist-put d :status 'superseded)
          (plist-put d :supersede-reason (alist-get 'reason data))
          (plist-put d :replacement (alist-get 'replacement data)))
        #'templedb-agent--rerender-decisions))
      ("agent.section.evidence.add"
       (templedb-agent--section-add-entry
        'templedb-agent--evidence
        (list :id (alist-get 'id data)
              :text (alist-get 'text data)
              :supports (alist-get 'supports data)
              :refs (append (alist-get 'refs data) nil)
              :strength (alist-get 'strength data)
              :active t
              :timestamp (format-time-string "%FT%T"))
        #'templedb-agent--rerender-evidence))
      ("agent.section.evidence.retract"
       (templedb-agent--section-update-entry
        'templedb-agent--evidence (alist-get 'id data)
        (lambda (e)
          (plist-put e :active :json-false)
          (plist-put e :retract-reason (alist-get 'reason data)))
        #'templedb-agent--rerender-evidence))
      ("agent.section.todo.add"
       (templedb-agent--section-add-entry
        'templedb-agent--todos
        (list :id (alist-get 'id data)
              :text (alist-get 'text data)
              :priority (when-let ((p (alist-get 'priority data)))
                          (intern (if (symbolp p) (symbol-name p) p)))
              :done nil
              :timestamp (format-time-string "%FT%T"))
        #'templedb-agent--rerender-todos))
      ("agent.section.todo.done"
       (templedb-agent--section-update-entry
        'templedb-agent--todos (alist-get 'id data)
        (lambda (todo) (plist-put todo :done t))
        #'templedb-agent--rerender-todos))
      ("agent.section.todo.remove"
       (templedb-agent--section-remove-entry
        'templedb-agent--todos (alist-get 'id data)
        #'templedb-agent--rerender-todos))
      ("agent.section.question.add"
       (templedb-agent--section-add-entry
        'templedb-agent--open-questions
        (list :id (alist-get 'id data)
              :text (alist-get 'text data)
              :answered nil
              :answer nil
              :timestamp (format-time-string "%FT%T"))
        #'templedb-agent--rerender-questions))
      ("agent.section.question.answered"
       (templedb-agent--section-update-entry
        'templedb-agent--open-questions (alist-get 'id data)
        (lambda (q)
          (plist-put q :answered t)
          (plist-put q :answer (alist-get 'answer data)))
        #'templedb-agent--rerender-questions))
      ("agent.section.question.remove"
       (templedb-agent--section-remove-entry
        'templedb-agent--open-questions (alist-get 'id data)
        #'templedb-agent--rerender-questions))
      ("agent.section.dynamic.write"
       (let ((section-name (alist-get 'section data))
             (mode (or (alist-get 'mode data) "append"))
             (entry (list :id (alist-get 'id data)
                          :text (alist-get 'text data)
                          :timestamp (format-time-string "%FT%T"))))
         (cond
          ((or (equal mode "replace") (eq mode 'replace))
           (templedb-agent--dynamic-replace section-name (list entry)))
          (t
           (templedb-agent--dynamic-add-entry section-name entry)))))
      ("agent.section.dynamic.remove"
       (let ((section-name (alist-get 'section data))
             (id (alist-get 'id data)))
         (if id
             (templedb-agent--dynamic-remove-entry section-name id)
           ;; No id → clear the whole section.
           (templedb-agent--dynamic-replace section-name nil))))
      ("agent.exchange.suggestions.write"
       ;; Payload: {suggestions: ["text 1", "text 2", ...]}. Attaches to
       ;; the last (current) exchange as a "Try next" block below Assistant.
       (let ((suggestions (append (alist-get 'suggestions data) nil)))
         (templedb-agent--set-suggestions suggestions))))))

;;;; Agent-to-user asks (mcp__templedb__templedb_ask_user)

(defvar templedb-agent--asks-seen (make-hash-table :test 'equal)
  "Ask ids already prompted for, so a redelivered event cannot double-prompt.")

(defvar templedb-agent--ask-queue nil
  "Prompts waiting their turn at the minibuffer, oldest first.")

(defun templedb-agent--ask-enqueue (fn)
  "Call FN from the command loop once no minibuffer is active.
With several agents running, prompting at once stacked one agent's
question on top of another's, or on whatever you were typing: keys went
to the wrong prompt, and the one underneath looked hung."
  (setq templedb-agent--ask-queue
        (append templedb-agent--ask-queue (list fn)))
  (run-at-time 0 nil #'templedb-agent--ask-pump))

(defun templedb-agent--ask-pump ()
  "Run the oldest queued prompt, or look again shortly if one is active."
  (when templedb-agent--ask-queue
    (if (> (minibuffer-depth) 0)
        (run-at-time 0.5 nil #'templedb-agent--ask-pump)
      (unwind-protect
          (funcall (pop templedb-agent--ask-queue))
        (when templedb-agent--ask-queue
          (run-at-time 0 nil #'templedb-agent--ask-pump))))))

(defun templedb-agent--handle-ask-question (data)
  "Queue the questions in DATA to be asked from the command loop.

Deliberately does NOT prompt here.  This function runs inside the agent
process filter, and `completing-read' must never block in a filter:
while the minibuffer waits for input Emacs keeps reading subprocess
output, so the filter is re-entered and re-renders the agent buffer
underneath the live minibuffer.  The visible result was that the prompt
and your half-typed option reappeared on every redraw and RET never
took, which made an option impossible to select.  `run-at-time' 0 hands
the prompt to the top-level event loop, where blocking is legal."
  (let ((ask-id (alist-get 'ask_id data))
        (questions (alist-get 'questions data)))
    (cond
     ((not (and ask-id questions))
      (message "Temple Agent: malformed ask event, ignoring"))
     ;; Redelivery: the service marks asks dispatched, but a restarted
     ;; poll loop or a replayed event must not open a second minibuffer.
     ((gethash ask-id templedb-agent--asks-seen) nil)
     (t
      ;; Post a marker on the current exchange so the log shows Claude
      ;; asked, before the prompt appears.
      (templedb-agent--add-message
       "Ask"
       (mapconcat (lambda (q)
                    (format "Q: %s" (alist-get 'question q)))
                  questions "\n"))
      (when (> (minibuffer-depth) 0)
        (message "Temple Agent: %s is asking; it will prompt when this minibuffer closes"
                 (buffer-name)))
      (let ((buf (current-buffer)))
        (templedb-agent--ask-enqueue
         (lambda ()
           ;; Claim the id HERE, not before scheduling this timer.
           ;;
           ;; Marking it seen up front made the dedup eat the retry: if
           ;; the buffer was dead by the time this fired, the prompt was
           ;; skipped, yet the id stayed claimed — so the poll loop's
           ;; redelivery, the one thing that could still surface the
           ;; question, was suppressed for the life of the Emacs
           ;; session. The ask then sat pending until it expired an hour
           ;; later, and from the outside that is indistinguishable from
           ;; "the agent asked me something and I never got a prompt".
           ;;
           ;; Claiming it inside the timer keeps the double-prompt
           ;; guarantee the dedup exists for -- timers run on the
           ;; command loop, one at a time, so two redeliveries cannot
           ;; interleave between this gethash and the puthash -- while
           ;; leaving an unprompted ask eligible for redelivery.
           (when (and (buffer-live-p buf)
                      (not (gethash ask-id templedb-agent--asks-seen)))
             (puthash ask-id t templedb-agent--asks-seen)
             (with-current-buffer buf
               (templedb-agent--ask-questions ask-id questions))))))))))

(defun templedb-agent--ask-prompt (question-text)
  "Collapse QUESTION-TEXT into a single-line minibuffer prompt.
Embedded newlines make the prompt span lines, which breaks completion
UIs and pushes the candidates off screen."
  (let ((one-line (string-trim
                   (replace-regexp-in-string "[ \t\n\r]+" " "
                                             (or question-text "")))))
    (concat one-line (if (string-suffix-p "?" one-line) " " ": "))))

(defun templedb-agent--ask-option-label (option)
  "Label string for OPTION, which may be an alist or a bare string.

The roster's reader carried a `(format \"%s\" o)' fallback for the bare
case, so something upstream does emit it; keep tolerating it rather than
letting one malformed option turn a question into an unanswerable one."
  (or (and (consp option) (alist-get 'label option))
      (and (stringp option) option)
      (format "%s" option)))

(defun templedb-agent--ask-option-description (option)
  "Description for OPTION, or nil when it has none."
  (and (consp option) (alist-get 'description option)))

(defun templedb-agent--ask-annotations (options)
  "Completion properties annotating each label in OPTIONS with its description.

Shared by the in-session prompt and the roster's answer command so the
two cannot drift: they previously differed on whether descriptions were
shown at all, and the roster -- the one you reach for when the in-session
prompt was missed -- was the one showing bare labels."
  (let ((descs (mapcar (lambda (o)
                         (cons (templedb-agent--ask-option-label o)
                               (or (templedb-agent--ask-option-description o)
                                   "")))
                       options)))
    (list :annotation-function
          (lambda (label)
            (let ((desc (cdr (assoc label descs))))
              (unless (or (null desc) (string-empty-p desc))
                (concat "  " desc)))))))

(defconst templedb-agent--ask-done "[done]"
  "Candidate that ends a multi-select question.")

(defun templedb-agent--ask-read-several (prompt labels)
  "Read one or more of LABELS for PROMPT, one at a time, as a list.
Not `completing-read-multiple': it splits the input on commas, so a label
containing one could be selected but never accepted."
  (let ((picked (list (completing-read prompt labels nil t))) next)
    (while (and (setq labels (remove (car picked) labels))
                (not (equal (setq next (completing-read
                                        (format "%s(%d picked) " prompt
                                                (length picked))
                                        (cons templedb-agent--ask-done labels)
                                        nil t))
                            templedb-agent--ask-done)))
      (push next picked))
    (nreverse picked)))

(defun templedb-agent--ask-read-choice (prompt options &optional multi)
  "Read one of OPTIONS for PROMPT, or free text when OPTIONS is empty.
Read several, as a list, when MULTI is t. Only t counts: MULTI comes from
JSON, whose false arrives as the non-nil `:json-false'. Testing it for
non-nil sent single-choice questions to the multi-select prompt, which
refused every option with a comma in it.

REQUIRE-MATCH is t whenever there are options, deliberately and in both
callers. An options list is a closed set the agent branches on, so an
off-list answer is not a different choice -- it is an unusable one. The
roster used to pass nil here, which accepted whatever you had typed: a
half-completed label went back as the answer and the agent acted on a
string that matched no branch. Refusing at RET is the lesser failure,
and C-g is always available to decline outright.

Free text stays free when the question ships no options; those are
genuinely open questions."
  (let ((enable-recursive-minibuffers t)   ; an ask can land mid-minibuffer
        (completion-extra-properties (templedb-agent--ask-annotations options)))
    (if (null options)
        (read-string prompt)
      (let ((labels (mapcar #'templedb-agent--ask-option-label options)))
        (if (eq multi t)
            (templedb-agent--ask-read-several prompt labels)
          (completing-read prompt labels nil t))))))

(defun templedb-agent--ask-questions (ask-id questions)
  "Prompt for each of QUESTIONS, then send answers back under ASK-ID.
Must be called from the command loop, never from a process filter."
  (let ((answers '())
        (cancelled nil))
    (condition-case nil
        (dolist (q (append questions nil))
          (let* ((question-text (alist-get 'question q))
                 (options (append (alist-get 'options q) nil))
                 (choice (templedb-agent--ask-read-choice
                          ;; Say who is asking: it may not be the agent
                          ;; on screen.
                          (format "[%s #%s] %s"
                                  (or templedb-agent--project "agent")
                                  (or templedb-agent--session-id "?")
                                  (templedb-agent--ask-prompt question-text))
                          options
                          (alist-get 'multiSelect q))))
            (push (cons question-text choice) answers)))
      ;; C-g used to leave the MCP tool blocked for its full 600s timeout.
      (quit (setq cancelled t)))
    ;; Bind the result of nreverse: the old code called nreverse and then
    ;; reverse on the same variable, so the "Answered" line rendered a
    ;; truncated list whenever an ask carried more than one question.
    (setq answers (nreverse answers))
    (if cancelled
        (progn
          (templedb-agent--send
           "ask.respond"
           `((ask_id . ,ask-id)
             (response . ((cancelled . t)))))
          (templedb-agent--add-message "Answered" "(cancelled by user)"))
      (templedb-agent--send
       "ask.respond"
       `((ask_id . ,ask-id)
         (response . ((answers . ,answers)))))
      (templedb-agent--add-message
       "Answered"
       (mapconcat (lambda (a)
                    (format "%s → %s" (car a)
                            (if (listp (cdr a))
                                (mapconcat #'identity (cdr a) ", ")
                              (cdr a))))
                  answers "; ")))))

(defun templedb-agent--handle-agent-message (data)
  "Render a one-way message from the agent as an ewoc message entry."
  (let ((header (or (alist-get 'header data) "Message"))
        (body (or (alist-get 'body data) "")))
    (templedb-agent--add-message header body)
    (templedb-agent--auto-scroll)
    (templedb-agent--notify-if-hidden (format "Agent: %s" header))))

;;;; Org buffer rendering

(defun templedb-agent--render-buffer ()
  "Render the full agent Org buffer.
An unsent prompt and a goal survive it: a session is rendered again
when its process answers, and by then you may have started typing."
  (let ((inhibit-read-only t)
        (draft (templedb-agent--get-prompt-text))
        (goal (templedb-agent--get-goal-text)))
    (erase-buffer)
    (insert (format "#+TITLE: Temple Agent\n"))
    (insert (format "#+TDB_SESSION_ID: %s\n" (or templedb-agent--session-id "")))
    (insert (format "#+TDB_PROJECT: %s\n" (or templedb-agent--project "")))
    (insert (format "#+TDB_STATUS: %s\n\n" templedb-agent--status))

    ;; Toolbar: action buttons always visible above the folded Guide.
    (insert "Actions: ")
    (insert-text-button
     "[Close session]"
     'action (lambda (_) (templedb-agent-close))
     'follow-link t
     'help-echo "Cleanly close this agent session (C-c C-q)")
    (insert "  ")
    (insert-text-button
     "[Kill process]"
     'action (lambda (_) (templedb-agent-kill-process))
     'follow-link t
     'help-echo "Force-kill the agent subprocess (unstick a frozen session)")
    (insert "\n\n")

    ;; Guide (starts collapsed)
    (templedb-agent--insert-section 'guide "Guide")
    (insert "Temple Agent -- Claude Code inside Emacs.\n")
    (insert "Type your message under *Next Prompt*, then press =C-c C-c= to send.\n\n")
    (insert "| Section        | Purpose                                    | Editable |\n")
    (insert "|----------------+--------------------------------------------+----------|\n")
    (insert "| Now            | What Claude is currently doing              | no       |\n")
    (insert "| Conversation   | Message history and tool activity           | no       |\n")
    (insert "| Goal           | Session goal -- sent to Claude as guidance  | yes      |\n")
    (insert "| Context        | Projects and data sent with each message    | toggle   |\n")
    (insert "| Next Prompt    | Your next message to Claude                 | yes      |\n")
    (insert "| Notes          | Persistent notes (saved to DB)              | yes      |\n")
    (insert "| Scratch        | Scratch space (not sent)                    | yes      |\n\n")
    (insert "| Key            | Action                                     |\n")
    (insert "|----------------+--------------------------------------------|\n")
    (insert "| =C-c C-c=      | Send message                               |\n")
    (insert "| =C-c C-k=      | Cancel current run                         |\n")
    (insert "| =C-c C-r=      | Resume interrupted run                     |\n")
    (insert "| =, x a=        | Add project to context                     |\n")
    (insert "| =, x r=        | Remove project from context                |\n")
    (insert "| =, x t=        | Toggle context item                        |\n")
    (insert "| =, x f=        | Add project file to context (with picker)  |\n")
    (insert "| =, x b=        | Add current buffer to context              |\n")
    (insert "| =, x v=        | Add selected region to context             |\n")
    (insert "| =, x l=        | Show current context projects              |\n")
    (insert "| =, i=          | Send guidance while Claude works           |\n")
    (insert "| =, g=          | Refresh buffer from database               |\n")
    (insert "| =, s n=        | New session                                |\n")
    (insert "| =, s s=        | Switch session                             |\n")
    (insert "| =, s l=        | List sessions                              |\n")
    (insert "| =, s f=        | Fork session                               |\n")
    (insert "| =C-c C-q=      | Close session (clean)                      |\n")
    (insert "| =, /=          | Slash command (/compact, /review, /cost)   |\n")
    (insert "| =, P=          | Toggle plan mode (read-only)               |\n")
    (insert "| =, M=          | Switch model (sonnet, opus, haiku)         |\n")
    (insert "| =, p=          | Set permission mode                        |\n")
    (insert "| =, ?=          | Debug info (process, stderr, pending)      |\n")
    (insert "| =, K=          | Kill stuck process                         |\n")
    (insert "| =TAB=          | Fold/unfold section                        |\n\n")

    (insert "| Key (any buffer) | Action                                    |\n")
    (insert "|------------------+-------------------------------------------|\n")
    (insert "| =SPC a T A n=    | New agent session                         |\n")
    (insert "| =SPC a T A o=    | Open session by id                        |\n")
    (insert "| =SPC a T A l=    | List sessions (RET/k/K/g inside)          |\n")
    (insert "| =SPC a T A ?=    | Ask agent about symbol at point           |\n")
    (insert "| =M-x …-promote-region= | Turn selected Emacs text into durable |\n")
    (insert "|                  | agent work (gptel/Org/source all work)     |\n")
    (insert "| =SPC a T A L=    | Show agent work log (g/P/L/RET/? inside)  |\n")
    (insert "| =M-x …-openrouter= | New session on a non-Claude model (no    |\n")
    (insert "|                  | tools — converses, cannot act)            |\n\n")

    (insert "| Marker              | Where             | Meaning                              |\n")
    (insert "|---------------------+-------------------+--------------------------------------|\n")
    (insert "| =- [ ]= / =- [X]=   | Todo              | Open vs done checkbox.               |\n")
    (insert "| =~low~= etc.        | Todo              | Priority tag: low / medium / high.   |\n")
    (insert "| =[?]= / =[✓]=       | Open Questions    | Unanswered vs answered. Answered     |\n")
    (insert "|                     |                   | entries show =→ <answer>= inline.    |\n")
    (insert "| =[Nt · Xs]=         | Conversation      | Turn stats: tool count · duration.   |\n")
    (insert "|                     | exchange heading  | =Nf= slot appears when a tool        |\n")
    (insert "|                     |                   | failed, e.g. =[3t/1f · 2.4s]=.       |\n")
    (insert "| =[F:n T:n Q:n]=     | modeline          | Open counts: F Findings, T Todo,     |\n")
    (insert "|                     |                   | Dc Decisions, E Evidence, Q Open     |\n")
    (insert "|                     |                   | Questions, Dy Dynamic sections.      |\n")
    (insert "|                     |                   | Empty categories are elided.         |\n")
    (insert "| brief highlight     | any agent-        | Fresh-write fade: newly appended     |\n")
    (insert "|                     | writable entry    | entries flash then decay.            |\n\n")

    ;; Now
    (templedb-agent--insert-section 'now "Now")
    (insert "\n")
    (insert (or templedb-agent--now-text "Ready") "\n\n")

    (templedb-agent--insert-section 'conversation "Conversation")
    (insert "\n")
    ;; The Conversation body is exclusively owned by the ewoc from here down.
    ;; Nothing else may `insert' into the region between here and the next
    ;; section anchor (Goal) — all edits go through ewoc mutations.
    (setq templedb-agent--conv-ewoc
          (ewoc-create #'templedb-agent--pp-exchange nil nil t))
    ;; Goal (editable, sent to Claude)
    (templedb-agent--insert-section 'goal "Goal")
    (insert "\n")
    (insert "Set your goal here. It is sent to Claude with every message to keep the conversation focused.\n\n")

    ;; Context basket
    (templedb-agent--insert-section 'context "Context")
    (insert "\n")
    (templedb-agent--insert-context-basket)
    (insert "\n")
    (templedb-agent--insert-section 'next-prompt "Next Prompt")
    (insert "\n\n")
    ;; Agent-writable fixed sections (owned by the agent, not the user).
    ;; Empty on fresh render; populated via `agent.section.*' events.
    (templedb-agent--insert-section 'findings "Findings")
    (insert "\n\n")
    (templedb-agent--insert-section 'decisions "Decisions")
    (insert "\n\n")
    (templedb-agent--insert-section 'evidence "Evidence")
    (insert "\n\n")
    (templedb-agent--insert-section 'todo "Todo")
    (insert "\n\n")
    (templedb-agent--insert-section 'open-questions "Open Questions")
    (insert "\n\n")
    (templedb-agent--insert-section 'notes "Notes")
    (insert "\n\n")
    (templedb-agent--insert-section 'scratch "Scratch")
    (insert "\n\n")
    ;; Dynamic-section state reset on every full render; sections and
    ;; entries will re-materialize from event replay during
    ;; `--restore-conversation'.
    (setq templedb-agent--dynamic-section-order nil)
    (setq templedb-agent--dynamic-sections nil)
    (setq templedb-agent--findings nil)
    (setq templedb-agent--decisions nil)
    (setq templedb-agent--evidence nil)
    (setq templedb-agent--todos nil)
    (setq templedb-agent--open-questions nil)

    ;; Collapse the Guide section by default
    (goto-char (point-min))
    (when (re-search-forward "^\\* Guide" nil t)
      (org-cycle))
    (templedb-agent--fold-context)
    (when goal
      (templedb-agent--set-goal goal))
    (when (and draft (not (string-empty-p draft)))
      (save-excursion
        (goto-char (templedb-agent--section-body-start 'next-prompt))
        (insert draft "\n")))))

(defun templedb-agent--set-now (text)
  "Update the Now section."
  (setq templedb-agent--now-text text)
  (save-excursion
    (when-let ((now (templedb-agent--find-section 'now)))
      (goto-char now)
      (forward-line 1)                ; past heading
      (when (looking-at "\n") (forward-char 1))  ; past blank
      (let ((start (point))
            (end (templedb-agent--section-end 'now)))
        (let ((inhibit-read-only t))
          (delete-region start end)
          (goto-char start)
          (insert text "\n\n"))))))

(defun templedb-agent--set-status (status)
  "Update the session status."
  (setq templedb-agent--status status)
  (save-excursion
    (goto-char (point-min))
    (when (re-search-forward "^#\\+TDB_STATUS: .*$" nil t)
      (let ((inhibit-read-only t))
        (replace-match (format "#+TDB_STATUS: %s" status))))))

(defun templedb-agent--exchange-title (text)
  "Generate a short exchange title from user TEXT."
  (let ((first-line (car (split-string text "\n" t))))
    (if (> (length first-line) 70)
        (concat (substring first-line 0 70) "...")
      first-line)))

(defun templedb-agent--start-of-conversation ()
  "Return point at start of `* Conversation' heading, or `point-min'.
Uses the `templedb-section' text-property anchor set at render time,
so user-typed `* Conversation ...' lines inside another section can't
be mistaken for the real heading."
  (or (templedb-agent--find-section 'conversation) (point-min)))

(defun templedb-agent--end-of-conversation ()
  "Return point just before the section after the Conversation.
Uses the anchor system so this is robust to any user-typed content
that pattern-matches a heading."
  (templedb-agent--section-end 'conversation))

(defun templedb-agent--end-of-current-exchange ()
  "Return point at end of current exchange (last ** heading).
This is where assistant/tool content should be inserted --
before the next ** heading or before * Next Prompt.

Both searches are bounded so they can't cross section boundaries:
the backward search stops at * Conversation (can't find a stale **
in a prior section like * Guide), and the forward search stops at
end-of-conversation (can't overshoot into a later section's **
headings even though those come after * Next Prompt in the buffer)."
  (save-excursion
    (let ((conversation-end (templedb-agent--end-of-conversation))
          (conversation-start (templedb-agent--start-of-conversation)))
      (goto-char conversation-end)
      (if (re-search-backward "^\\*\\* " conversation-start t)
          (progn
            (forward-line 1)
            (if (re-search-forward "^\\*\\* " conversation-end t)
                (progn (beginning-of-line) (point))
              conversation-end))
        conversation-end))))

(defun templedb-agent--insert-conversation-entry (role text)
  "Insert a conversation entry under * Conversation.
User messages create a new exchange group heading (level 2) at the end.
Assistant/tool entries go at the end of the current exchange (level 3)."
  (if (equal role "user")
      ;; User message: new exchange at end of conversation
      (save-excursion
        (goto-char (templedb-agent--end-of-conversation))
        (let ((inhibit-read-only t))
          (insert (format "\n** %s\n\n*** User\n\n%s\n"
                          (templedb-agent--exchange-title text) text))))
    ;; Non-user: insert at end of current exchange
    (save-excursion
      (goto-char (templedb-agent--end-of-current-exchange))
      (let ((inhibit-read-only t))
        (insert (format "\n*** %s\n\n%s\n" (capitalize role) text))))))

(defun templedb-agent--start-streaming ()
  "Prepare for streaming assistant response within the current exchange."
  (setq templedb-agent--streaming-text "")
  (save-excursion
    (goto-char (templedb-agent--end-of-current-exchange))
    (let ((inhibit-read-only t))
      (insert "\n*** Assistant\n\n")
      (setq templedb-agent--streaming-marker (point-marker)))))

(defun templedb-agent--append-streaming (text)
  "Append TEXT to the streaming assistant response.
Uses `with-undo-amalgamate' so all streaming chunks become one undo entry."
  (setq templedb-agent--streaming-text
        (concat templedb-agent--streaming-text text))
  (when (and templedb-agent--streaming-marker
             (marker-buffer templedb-agent--streaming-marker))
    (with-undo-amalgamate
      (save-excursion
        (goto-char templedb-agent--streaming-marker)
        (let ((inhibit-read-only t))
          (insert text)
          (set-marker templedb-agent--streaming-marker (point)))))
    (templedb-agent--auto-scroll)))

(defun templedb-agent--finalize-streaming ()
  "Finalize the streaming response."
  (when templedb-agent--streaming-marker
    (save-excursion
      (goto-char templedb-agent--streaming-marker)
      (let ((inhibit-read-only t)) (insert "\n")))
    (set-marker templedb-agent--streaming-marker nil)
    (setq templedb-agent--streaming-marker nil))
  (setq templedb-agent--streaming-text ""))

;;; Semantic sub-grouping (file buckets, errors, stats)

(defvar-local templedb-agent--exchange-stats nil
  "Plist for the in-flight exchange:
`:start' (float-time), `:tools', `:failed', `:heading-marker'.")

(defun templedb-agent--short-path (path)
  "Shorten absolute PATH by replacing $HOME with `~'."
  (cond
   ((not (stringp path)) "Other")
   ((string-empty-p path) "Other")
   (t (let ((home (expand-file-name "~")))
        (if (string-prefix-p home path)
            (concat "~" (substring path (length home)))
          path)))))

(defun templedb-agent--tool-bucket-name (data)
  "Return the bucket heading name for a tool event DATA alist."
  (let ((target (alist-get 'tool_target data)))
    (if (and (stringp target) (not (string-empty-p target)))
        (templedb-agent--short-path target)
      "Other")))

(defun templedb-agent--current-exchange-start ()
  "Return point of the last `** ' heading in Conversation, or nil.
Bounded by `* Conversation' start so a `** ' left in an earlier
section (Guide help copy, quoted user text, etc.) can never masquerade
as an exchange heading and pull tool inserts into the wrong region."
  (save-excursion
    (goto-char (templedb-agent--end-of-conversation))
    (when (re-search-backward "^\\*\\* " (templedb-agent--start-of-conversation) t)
      (point))))

(defun templedb-agent--bucket-heading-regexp (name)
  "Regexp for a `*** NAME' bucket heading line."
  (format "^\\*\\*\\* %s$" (regexp-quote name)))

(defun templedb-agent--find-bucket (name)
  "Return point of `*** NAME' bucket in current exchange, or nil."
  (let ((start (templedb-agent--current-exchange-start))
        (end (templedb-agent--end-of-conversation)))
    (when start
      (save-excursion
        (goto-char start)
        (when (re-search-forward (templedb-agent--bucket-heading-regexp name) end t)
          (match-beginning 0))))))

(defun templedb-agent--bucket-content-end (bucket-point)
  "Return point at the end of the bucket starting at BUCKET-POINT.
Ends at the next `***' or `**' heading within the Conversation region,
or at end of Conversation. The `* Section' boundary is enforced by
`--end-of-conversation' (anchor-based), so we don't need the fragile
section-heading-regex here."
  (save-excursion
    (goto-char bucket-point)
    (forward-line 1)
    (let ((conv-end (templedb-agent--end-of-conversation)))
      (if (re-search-forward "^\\*\\*\\* \\|^\\*\\* " conv-end t)
          (match-beginning 0)
        conv-end))))

(defun templedb-agent--assert-in-conversation (pos where)
  "Warn if POS is past end-of-conversation. WHERE is a context string.
Returns t when out-of-range so callers can substitute a safe value."
  (let ((eoc (templedb-agent--end-of-conversation)))
    (when (> pos eoc)
      (message "[templedb-agent WARN] %s tried to insert at %d, past end-of-conv %d (delta %d). Backtrace: %S"
               where pos eoc (- pos eoc)
               (mapcar (lambda (frame) (nth 1 frame))
                       (nthcdr 2 (backtrace-frames))))
      t)))

(defun templedb-agent--find-or-create-bucket (name)
  "Return point at start of bucket NAME in the current exchange.
Creates the bucket if missing. `Errors' always sorts last.
Refuses to create past `--end-of-conversation' (defense in depth)."
  (or (templedb-agent--find-bucket name)
      (let* ((exchange-end (templedb-agent--end-of-conversation))
             (errors-point (unless (string= name "Errors")
                             (templedb-agent--find-bucket "Errors")))
             (insert-at (or errors-point exchange-end)))
        (when (templedb-agent--assert-in-conversation
               insert-at (format "find-or-create-bucket %s" name))
          (setq insert-at exchange-end))
        (save-excursion
          (goto-char insert-at)
          (let ((inhibit-read-only t)
                (start (point)))
            (insert (format "*** %s\n" name))
            start)))))

;;; Exchange stats (headline badge)

(defun templedb-agent--reset-exchange-stats ()
  "Start a fresh stats record for a new user exchange."
  (setq templedb-agent--exchange-stats
        (list :start (float-time) :tools 0 :failed 0 :heading-marker nil)))

(defun templedb-agent--record-exchange-heading ()
  "Anchor stats to the current `** ' exchange heading via a marker."
  (when-let ((pos (templedb-agent--current-exchange-start))
             (stats templedb-agent--exchange-stats))
    (let ((m (copy-marker pos)))
      (setq templedb-agent--exchange-stats
            (plist-put stats :heading-marker m)))))

(defun templedb-agent--bump-stat (key)
  "Increment plist KEY in current exchange stats."
  (when templedb-agent--exchange-stats
    (setq templedb-agent--exchange-stats
          (plist-put templedb-agent--exchange-stats
                     key
                     (1+ (or (plist-get templedb-agent--exchange-stats key) 0))))))

(defun templedb-agent--finalize-exchange-stats ()
  "Rewrite the current `** ' exchange heading with a `[Nt · Xs]' badge."
  (when-let* ((stats templedb-agent--exchange-stats)
              (m (plist-get stats :heading-marker))
              ((markerp m))
              ((marker-buffer m)))
    (let* ((tools (or (plist-get stats :tools) 0))
           (failed (or (plist-get stats :failed) 0))
           (start (plist-get stats :start))
           (dur (- (float-time) (or start (float-time))))
           (badge (if (> failed 0)
                      (format " [%dt/%df · %.1fs]" tools failed dur)
                    (format " [%dt · %.1fs]" tools dur))))
      (save-excursion
        (goto-char m)
        (beginning-of-line)
        (when (looking-at "^\\(\\*\\* .*?\\)\\(?: \\[[^]]+\\]\\)?$")
          (let ((inhibit-read-only t)
                (title (match-string 1)))
            (replace-match (concat title badge) t t))))
      (set-marker m nil))
    (setq templedb-agent--exchange-stats nil)))

;;; Progressive collapse

(defun templedb-agent--collapse-old-exchanges ()
  "Fold all `** ' exchange subtrees except the last.
Gated on point being at `point-max' so we don't disrupt mid-scroll reading."
  (when (eq (point) (point-max))
    (save-excursion
      (goto-char (point-min))
      (when (re-search-forward "^\\* Conversation$" nil t)
        (let ((end (templedb-agent--end-of-conversation))
              (last-start (templedb-agent--current-exchange-start)))
          (while (re-search-forward "^\\*\\* " end t)
            (unless (and last-start (= (match-beginning 0) last-start))
              (save-excursion
                (beginning-of-line)
                (ignore-errors (outline-hide-subtree))))))))))

;;; Rich tool display

(defun templedb-agent--insert-rich-tool (summary data status)
  "Insert a rich tool heading under a `*** <bucket>' file group.
Uses TOOL_ID property for reliable matching when completing."
  (let* ((tool-name (alist-get 'tool_name data))
         (tool-input (alist-get 'tool_input data))
         (tool-id (or (alist-get 'tool_id data) (format "t%d" (random 100000))))
         (bucket (templedb-agent--tool-bucket-name data)))
    (with-undo-amalgamate
      (save-excursion
        (let* ((bucket-point (templedb-agent--find-or-create-bucket bucket))
               (insert-point (templedb-agent--bucket-content-end bucket-point)))
          (goto-char insert-point)
          (let ((inhibit-read-only t))
            (insert (format "**** %s %s\n" status (or summary tool-name "tool")))
            (insert (format ":PROPERTIES:\n:TOOL_ID: %s\n:END:\n" tool-id))
            (when (and tool-input (not (string-empty-p tool-input)))
              (let ((lang (cond
                           ((member tool-name '("Bash" "bash")) "shell")
                           ((member tool-name '("Edit" "edit")) "diff")
                           (t ""))))
                (insert (format "#+begin_src %s\n%s\n#+end_src\n"
                                lang
                                (templedb-agent--truncate-output tool-input 500))))))))))
  ;; Auto-scroll to show latest activity
  (templedb-agent--auto-scroll))

(defun templedb-agent--complete-rich-tool (summary data new-status)
  "Update a `**** RUNNING' tool heading to NEW-STATUS and append output.
Matches by TOOL_ID property for reliability, falls back to summary text.

Both searches are BOUNDED to the Conversation section so a stray
`:TOOL_ID:' or `**** RUNNING ...' left in Next Prompt (user paste),
Notes, or Scratch can't be mistaken for the real tool heading and
pull the output insert into the wrong
section. Prior to this fix, an unbounded backward search from
`point-max' was the leading cause of `tool completion ends up in
Next Prompt' reports."
  (let ((tool-output (alist-get 'tool_output data))
        (tool-id (alist-get 'tool_id data))
        (duration (alist-get 'duration data))
        (found nil)
        (conv-start (templedb-agent--start-of-conversation))
        (conv-end (templedb-agent--end-of-conversation)))
    (save-excursion
      ;; Try matching by TOOL_ID property first — searches within Conversation
      ;; only. Start at conv-end and walk backward.
      (when tool-id
        (goto-char conv-end)
        (while (and (not found)
                    (re-search-backward
                     (format ":TOOL_ID: %s" (regexp-quote tool-id))
                     conv-start t))
          ;; Found the property — go back to the tool heading (4 stars).
          ;; Bound to conv-start so we can't cross section boundaries.
          (when (re-search-backward "^\\*\\*\\*\\* RUNNING " conv-start t)
            (setq found t))))
      ;; Fallback: match by summary text, same bounding.
      (unless found
        (goto-char conv-end)
        (when (re-search-backward
               (format "^\\*\\*\\*\\* RUNNING %s$"
                       (regexp-quote (or summary "")))
               conv-start t)
          (setq found t)))
      (when found
        (let ((inhibit-read-only t))
          (let ((status-str (if duration
                                (format "%s %s (%.1fs)" new-status (or summary "") duration)
                              (format "%s %s" new-status (or summary "")))))
            (looking-at "^\\*\\*\\*\\* RUNNING .*$")
            (replace-match (format "**** %s" status-str) t t))
          ;; Skip past properties and src block
          (forward-line 1)
          (when (looking-at "^:PROPERTIES:")
            (re-search-forward "^:END:" nil t)
            (forward-line 1))
          (when (looking-at "^#\\+begin_src")
            (re-search-forward "^#\\+end_src" nil t)
            (forward-line 1))
          (when (and tool-output (not (string-empty-p tool-output)))
            (insert (format "#+begin_example\n%s\n#+end_example\n"
                            (templedb-agent--truncate-output tool-output 1000)))))))))

(defun templedb-agent--insert-error-entry (summary data duration)
  "Add a scannable summary line under `*** Errors' for a failed tool.
Full detail already lives in the file bucket; this is just a cross-index."
  (let ((tool-id (alist-get 'tool_id data)))
    (save-excursion
      (let* ((bucket-point (templedb-agent--find-or-create-bucket "Errors"))
             (insert-point (templedb-agent--bucket-content-end bucket-point)))
        (goto-char insert-point)
        (let ((inhibit-read-only t))
          (insert (format "- FAILED %s%s%s\n"
                          (or summary "tool")
                          (if duration (format " (%.1fs)" duration) "")
                          (if tool-id (format "  [TOOL_ID: %s]" tool-id) ""))))))))

(defun templedb-agent--section-of-point (&optional pos)
  "Return the section-id containing POS (default `point'), or nil.
Walks backward from POS to the nearest `templedb-section' heading
anchor. Used by auto-scroll to decide whether the user is actively
editing (Next Prompt / scratch space) or passively watching."
  (save-excursion
    (goto-char (or pos (point)))
    (or (get-text-property (point) 'templedb-section)
        (let ((prev (previous-single-property-change
                     (point) 'templedb-section)))
          (and prev (get-text-property (max 1 (1- prev))
                                       'templedb-section))))))

(defun templedb-agent--auto-scroll ()
  "Scroll the agent buffer window to show the latest content.

Only moves point when the user's cursor is inside the Conversation
section (or before it — Guide/Now). If the user is typing in Next
Prompt, editing Goal/Scratch/Notes, or in the
agent-writable sections (Findings through Open Questions, dynamic),
the scroll is a no-op — otherwise every streaming chunk and tool
event yanks point out of what they're typing into whatever
happens to be at `point-max' (usually Scratch)."
  (when-let ((win (get-buffer-window (current-buffer))))
    (let* ((section (templedb-agent--section-of-point))
           (user-editing
            (memq section '(goal context next-prompt findings decisions evidence
                            todo open-questions notes scratch)))
           (in-dynamic (and section
                            (string-prefix-p "dynamic:"
                                             (symbol-name section)))))
      (unless (or user-editing in-dynamic)
        ;; Scroll WIN without selecting it — otherwise if the user
        ;; was focused in another window/frame (checking email while
        ;; the agent streams), --auto-scroll would steal focus to
        ;; the agent buffer. `set-window-point' + `set-window-start'
        ;; move only WIN's view, leaving `selected-window' alone.
        (let* ((end (point-max))
               (h (window-body-height win))
               (start (save-excursion
                        (goto-char end)
                        (forward-line (- 3 h))
                        (line-beginning-position))))
          (set-window-point win end)
          (set-window-start win start))))))

(defun templedb-agent--truncate-output (text max-len)
  "Truncate TEXT for display, showing line count if truncated."
  (if (<= (length text) max-len)
      text
    (let* ((truncated (substring text 0 max-len))
           (total-lines (length (split-string text "\n")))
           (shown-lines (length (split-string truncated "\n"))))
      (format "%s\n... +%d lines" truncated (- total-lines shown-lines)))))

(defun templedb-agent--insert-past-tool-event (event)
  "Insert a past tool.* EVENT as a level-3 heading in the current exchange.
Live runs use rich blocks (see `--insert-rich-tool'); reload only replays
STATUS/summary because we don't persist enough state to rebuild the blocks."
  (let ((event-type (alist-get 'event_type event))
        (summary (or (alist-get 'summary event) "")))
    (when (and event-type (string-prefix-p "tool." event-type))
      (let ((status (pcase event-type
                      ("tool.started"   "RUNNING")
                      ("tool.completed" "DONE")
                      ("tool.failed"    "FAILED"))))
        (when status
          (save-excursion
            (goto-char (templedb-agent--end-of-current-exchange))
            (let ((inhibit-read-only t))
              (insert (format "\n*** %s %s\n" status summary)))))))))

(defun templedb-agent--restore-conversation (messages events-by-run)
  "Restore conversation from saved MESSAGES with tool events from EVENTS-BY-RUN.
Builds one exchange plist per user message and pushes it into the ewoc.
Assistant text and per-run tool events are folded into the matching
exchange so the reload looks identical to a live session."
  (when templedb-agent--conv-ewoc
    (let (current-ex)
      (dolist (msg (append messages nil))
        (let ((role (alist-get 'role msg))
              (text (alist-get 'content_text msg))
              (run-id (alist-get 'run_id msg)))
          (cond
           ((and (equal role "user") text (not (string-empty-p text)))
            ;; Push a new exchange with the user text.
            (setq current-ex (templedb-agent--make-exchange :user-text text))
            (ewoc-enter-last templedb-agent--conv-ewoc current-ex))
           ((and (equal role "assistant") current-ex)
            ;; Stamp assistant text onto the current exchange.
            (when (and text (not (string-empty-p text)))
              (plist-put current-ex :assistant-text text))
            (plist-put current-ex :assistant-done t)
            ;; Attach persisted tool events from this assistant's run.
            (when (and run-id events-by-run)
              (let* ((run-key (intern (format "%s" run-id)))
                     (events (alist-get run-key events-by-run)))
                (dolist (event (append events nil))
                  (templedb-agent--restore-tool-event current-ex event))))
            ;; Node was mutated in place; re-render it.
            (ewoc-invalidate templedb-agent--conv-ewoc
                             (templedb-agent--last-exchange-node)))))))))

(defun templedb-agent--restore-tool-event (ex event)
  "Fold one persisted tool.* EVENT into exchange plist EX (in place).
Only enough state is reconstructed to show status + summary; full input/
output blobs are not persisted per event, so we can't reproduce them."
  (let ((event-type (alist-get 'event_type event))
        (summary (or (alist-get 'summary event) "")))
    (when (and event-type (string-prefix-p "tool." event-type))
      (let* ((status (pcase event-type
                       ("tool.started"   'running)
                       ("tool.completed" 'done)
                       ("tool.failed"    'failed)))
             (tool-id (or (alist-get 'tool_id event) (format "restored-%d" (random 1000000))))
             (bucket "Other")
             (tool (list :id tool-id :name summary :input ""
                         :bucket bucket :status status
                         :summary summary :output nil :duration nil))
             (buckets (plist-get ex :buckets))
             (pair (assoc bucket buckets)))
        (if pair
            (setcdr pair (append (cdr pair) (list tool)))
          (plist-put ex :buckets
                     (append buckets (list (cons bucket (list tool))))))
        (when (eq status 'failed)
          (let ((stats (plist-get ex :stats)))
            (plist-put stats :failed (1+ (or (plist-get stats :failed) 0)))))
        (let ((stats (plist-get ex :stats)))
          (plist-put stats :tools (1+ (or (plist-get stats :tools) 0))))))))

;;;; User commands

(defun templedb-agent--get-prompt-text ()
  "Get the text from the Next Prompt section."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start 'next-prompt)))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (string-trim (buffer-substring-no-properties start end))))))

(defun templedb-agent--clear-prompt ()
  "Clear the Next Prompt section."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start 'next-prompt)))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (let ((inhibit-read-only t))
          (delete-region start end)
          (goto-char start)
          (insert "\n"))))))

(defun templedb-agent-send ()
  "Send the message in Next Prompt to the agent."
  (interactive)
  (let ((text (templedb-agent--get-prompt-text)))
    (when (or (null text) (string-empty-p text))
      (user-error "No message to send. Type in the Next Prompt section"))
    ;; Before anything clears the prompt, so the text survives.
    (unless templedb-agent--session-id
      (user-error "Session is still starting; try again in a moment"))
    ;; Auto-set goal from first message
    (templedb-agent--auto-goal-from-message text)
    ;; The server auto-titles from this same message. Derive it here too,
    ;; so the buffer stops being "#357" the moment it has a job — waiting
    ;; for a reopen to learn its own title is what made a dispatched fleet
    ;; unreadable.
    (unless templedb-agent--session-title
      (setq templedb-agent--session-title
            (templedb-agent--title-from-message text))
      (templedb-agent--retitle-buffer))
    ;; Fold prior exchanges before appending the new one (gated on eob).
    (templedb-agent--collapse-old-exchanges)
    ;; Push a new exchange node into the ewoc for this turn.
    (templedb-agent--enter-exchange text)
    (templedb-agent--clear-prompt)
    (if (equal templedb-agent--status "running")
        (templedb-agent--send
         "message.queue"
         `((session_id . ,templedb-agent--session-id)
           (content . ,text)
           (context . ,(templedb-agent--build-context-payload)))
         (lambda (_result) (message "Message queued (Claude is working)")))
      (templedb-agent--send
       "message.send"
       `((session_id . ,templedb-agent--session-id)
         (content . ,text)
         (context . ,(templedb-agent--build-context-payload)))
       (lambda (_result) nil)))))

(defun templedb-agent-cancel ()
  "Cancel the current run."
  (interactive)
  (templedb-agent--send
   "run.cancel"
   `((session_id . ,templedb-agent--session-id))
   (lambda (_result) (message "Run cancelled"))))

(defun templedb-agent-resume ()
  "Resume an interrupted run."
  (interactive)
  (templedb-agent--send
   "run.resume"
   `((session_id . ,templedb-agent--session-id)
     (context . ,(templedb-agent--build-context-payload)))
   (lambda (_result) nil)))

(defcustom templedb-agent-checkout-path
  "~/.config/templedb/checkouts/templedb/integrations/emacs/templedb-agent.el"
  "Path to the writable checkout copy of templedb-agent.el.
Used by `templedb-agent-reload-from-checkout' to iterate on the
elisp without a NixOS rebuild. The default matches the standard
`templedb project checkout` layout."
  :type 'string
  :group 'templedb-agent)

(defun templedb-agent-reload-from-checkout ()
  "Reload templedb-agent.el from the writable checkout copy.

Phase 0 escape hatch for the Emacs layer (companion to
`TEMPLEDB_DEV_MODE=1' which does the same job for the CLI).
Home-manager owns the top-level symlink at
`~/.emacs.d/private/local-layers/templedb', so a filesystem
symlink swap is fragile; instead we do the load-path override
inside Emacs itself. Same effect for the user \(edit the
checkout, see changes live\), no fight with home-manager.

Reloads the file at `templedb-agent-checkout-path'. Definitions
in that file override the ones loaded from the nix store until
Emacs restarts. Won't help with buffer-local state or timers
that were captured against the old code; when in doubt, close
and reopen the agent buffer after reload.

Bound to \\[templedb-agent-reload-from-checkout] in
`templedb-agent-mode-map'. Also callable via `M-x'."
  (interactive)
  (let ((path (expand-file-name templedb-agent-checkout-path)))
    (cond
     ((not (file-exists-p path))
      (message
       "templedb-agent reload: checkout not found at %s (run `templedb project checkout templedb ...' first)"
       path))
     (t
      (load-file path)
      (message "templedb-agent reloaded from checkout: %s" path)))))

(defun templedb-agent-guide (guidance)
  "Send GUIDANCE to influence the current run."
  (interactive "sGuidance: ")
  (templedb-agent--add-message "Guidance" guidance)
  (templedb-agent--send
   "message.send"
   `((session_id . ,templedb-agent--session-id)
     (content . ,(format "[Guidance] %s" guidance))
     ;; Carries the permission mode; without it plan mode was dropped.
     (context . ,(templedb-agent--build-context-payload)))
   (lambda (_result) nil)))

(defun templedb-agent-slash (command)
  "Send a slash COMMAND to Claude (e.g. /compact, /review, /cost)."
  (interactive "sSlash command: ")
  (let ((cmd (if (string-prefix-p "/" command) command (concat "/" command))))
    (templedb-agent--enter-exchange cmd)
    (templedb-agent--send
     "message.send"
     `((session_id . ,templedb-agent--session-id)
       (content . ,cmd)
       (context . ,(templedb-agent--build-context-payload)))
     (lambda (_result) nil))))

(defun templedb-agent-set-permission-mode (mode)
  "Set the permission MODE for this session."
  (interactive
   (list (completing-read "Permission mode: "
                          '("bypassPermissions" "acceptEdits" "plan" "default")
                          nil t)))
  (setq templedb-agent-permission-mode mode)
  (message "Permission mode: %s" mode))

(defun templedb-agent-plan-mode ()
  "Toggle plan mode, from the next message on, in every agent buffer.
The file-editing tools are blocked. Shell commands are not: Claude is
told not to change anything with them, but nothing stops it.  Verified
against the CLI on 2026-12-26."
  (interactive)
  (if (equal templedb-agent-permission-mode "plan")
      (progn
        (setq templedb-agent-permission-mode "bypassPermissions")
        (message "Plan mode OFF (full permissions)"))
    (setq templedb-agent-permission-mode "plan")
    (message "Plan mode ON (file edits blocked; shell commands only discouraged)")))

(defconst templedb-agent--claude-models '("sonnet" "opus" "haiku")
  "Model aliases the `claude' CLI accepts.")

(defun templedb-agent--models-for-provider (provider &optional refresh)
  "Candidate model ids for PROVIDER.
OpenRouter's catalogue is fetched (and cached); claude-code's aliases
are a fixed list, because the CLI resolves them itself and there is no
endpoint to ask."
  (if (equal provider "openrouter")
      (templedb-agent--openrouter-models refresh)
    templedb-agent--claude-models))

(defun templedb-agent-set-model (model)
  "Switch this session to MODEL, effective from the next turn.

Completes against the session's own provider: OpenRouter's live
catalogue for an `openrouter' session, the `claude' CLI's aliases
otherwise. A prefix argument re-fetches the catalogue.

This used to assign `templedb-agent-default-model' and nothing else — a
global consulted only when a session is *created*. Pressing it in a
live buffer therefore changed nothing about that session while printing
\"Model: opus\", which is a worse outcome than having no key at all. It
now goes through `session.set_model', and the service refuses while a
run is in flight rather than splitting one turn's output and cost
across two model ids."
  (interactive
   (list (completing-read
          "Model: "
          (templedb-agent--models-for-provider
           templedb-agent--provider current-prefix-arg)
          nil nil)))
  (if (not templedb-agent--session-id)
      ;; No session yet: the global default is the only thing that can
      ;; carry a choice forward, and here it genuinely does.
      (progn
        (setq templedb-agent--model model
              templedb-agent-default-model model)
        (message "Model for the next session: %s" model))
    (templedb-agent--send
     "session.set_model"
     `((session_id . ,templedb-agent--session-id)
       (model . ,model))
     (lambda (result)
       (let ((session (alist-get 'session result)))
         (setq templedb-agent--model (alist-get 'model session))
         (templedb-agent--render-buffer)
         (message "Model: %s (from the next turn)"
                  (alist-get 'model session)))))))

(defun templedb-agent-refresh ()
  "Refresh the buffer from database state."
  (interactive)
  (templedb-agent--send
   "session.open"
   `((session_id . ,templedb-agent--session-id))
   (lambda (result)
     (let ((in-prompt (eq (templedb-agent--section-of-point) 'next-prompt))
           (session (alist-get 'session result))
           (messages (alist-get 'messages result))
           (events-by-run (alist-get 'events_by_run result))
           (notes (alist-get 'notes result))
           (sections (alist-get 'sections result))
           (pos (point)))
       (setq templedb-agent--status (alist-get 'status session))
       (setq templedb-agent--project
             (or (alist-get 'project_slug session) templedb-agent--project))
       (setq templedb-agent--session-title
             (or (alist-get 'title session) templedb-agent--session-title))
       (setq templedb-agent--provider
             (or (alist-get 'provider_name session) templedb-agent--provider))
       (templedb-agent--retitle-buffer)
       (templedb-agent--render-buffer)
       (when messages
         (templedb-agent--restore-conversation messages events-by-run))
       (when notes
         (when-let ((g (alist-get 'goal_org notes)))
           (templedb-agent--set-section-text "Goal" g))
         (when-let ((n (alist-get 'notes_org notes)))
           (templedb-agent--set-section-text "Notes" n))
         (when-let ((s (alist-get 'scratch_org notes)))
           (templedb-agent--set-section-text "Scratch" s)))
       (templedb-agent--restore-sections sections)
       (if in-prompt
           (templedb-agent--show-prompt)
         (goto-char (min pos (point-max))))))))

;;;; Buffer names and spacemacs layouts
;;
;; Two complaints with one cause. A session buffer used to be named for
;; whatever we happened to know when we created it — a project slug, or a
;; bare `#357' — and nothing renamed it once the session had an identity.
;; Dispatch five agents and the buffer list grows five rows that differ
;; only by a number you then have to look up in the roster, and all five
;; land in whichever layout you were working in.
;;
;; So two things. Names carry project, id and the session's own title
;; (the first 80 characters of its first user message — the same string
;; `fleet' and the roster show), and `templedb-agent--retitle-buffer' is
;; called every time one of those three becomes known; it is idempotent,
;; so calling it on every session event is fine. And each session buffer
;; is claimed by a spacemacs layout — a persp-mode perspective — so the
;; fleet stops piling into the layout you are reading code in.
;;
;; Everything persp here is guarded twice: on `persp-mode' actually being
;; on, and on a `condition-case' around the calls. A perspective is a
;; convenience; failing to get one must never stop a session opening.

;; Both are defined further down the file, with the roster. Declared here
;; so the `let' below binds the defcustom dynamically rather than quietly
;; making a lexical variable of the same name.
(defvar templedb-agent-roster-recent-days)
(defvar templedb-agent--overseer-buffer)

;; persp-mode is optional: these are only ever called behind
;; `templedb-agent--persp-active-p'.
(declare-function persp-get-by-name "persp-mode" (name &optional phash default))
(declare-function persp-add-new "persp-mode" (name &optional phash))
(declare-function persp-add-buffer "persp-mode" (&rest args))
(declare-function persp-remove-buffer "persp-mode" (&rest args))
(declare-function persp-contain-buffer-p "persp-mode" (&rest args))
(declare-function persp-frame-switch "persp-mode" (name &optional frame))
(declare-function persp-switch "persp-mode" (name &optional frame))
(declare-function persp-persps "persp-mode" (&rest args))
(declare-function persp-name "persp-mode" (persp))
(declare-function perspective-p "persp-mode" (obj))

(defcustom templedb-agent-buffer-name-title-width 36
  "Characters of the session title to keep in a buffer name.
The whole title can be 80 characters, which is longer than most
buffer-switcher columns. Nil keeps all of it."
  :type '(choice (const :tag "Whole title" nil) integer)
  :group 'templedb-agent)

(defcustom templedb-agent-perspectives 'project
  "Which spacemacs layout a Temple Agent session buffer belongs in.

  `project'  one layout per project — `@woofs_projects'. The default:
             layouts are long-lived and shared by every session on the
             project, which is how you actually work on one.
  `fleet'    one layout for every agent, named by
             `templedb-agent-perspective-fleet-name'. The roster and the
             manager join it too, since in this mode the layout *is* the
             fleet view.
  `session'  one layout per session — `@agent#357'. Maximum isolation,
             and a layout to kill (`SPC l x') for every session you
             finish.
  nil        off; buffers land wherever they are created, as before.

Ignored unless `persp-mode' is on — without it there are no layouts to
put anything in."
  :type '(choice (const :tag "Per project" project)
                 (const :tag "One fleet layout" fleet)
                 (const :tag "Per session" session)
                 (const :tag "Off" nil))
  :group 'templedb-agent)

(defcustom templedb-agent-perspective-prefix "@"
  "Prefix for layout names this file creates.
`@' is the spacemacs convention for a named layout, which is what
`spacemacs|define-custom-layout' uses."
  :type 'string
  :group 'templedb-agent)

(defcustom templedb-agent-perspective-fleet-name "agents"
  "Layout name (after the prefix) used when `templedb-agent-perspectives'
is `fleet'."
  :type 'string
  :group 'templedb-agent)

(defcustom templedb-agent-perspective-switch t
  "If non-nil, opening a session switches the frame to its layout.
Nil files the buffer into its layout without moving you — which is what
you want when something is dispatching a batch of agents in the
background and you are reading something else."
  :type 'boolean
  :group 'templedb-agent)

(defun templedb-agent--clean-title (title)
  "Return TITLE as one truncated line fit for a buffer name, or nil."
  (when (stringp title)
    (let ((flat (string-trim (replace-regexp-in-string "[ \t\n\r]+" " " title))))
      (unless (string-empty-p flat)
        (if templedb-agent-buffer-name-title-width
            (truncate-string-to-width
             flat templedb-agent-buffer-name-title-width nil nil "…")
          flat)))))

(defun templedb-agent--title-from-message (text)
  "The title the server will derive from TEXT.
Mirrors the auto-title in `Service._run' (`src/agent/service.py') so the
buffer name and the roster row agree on what this session is called."
  (let ((head (string-trim (substring text 0 (min 80 (length text))))))
    (unless (string-empty-p head)
      (if (> (length text) 80) (concat head "...") head))))

(defun templedb-agent--buffer-name (&optional project session-id title)
  "Buffer name for a session, from as much of its identity as is known.
Everything is optional because identity arrives in pieces: the project
when you pick it, the id when `session.create' answers, the title when
the session is first given work."
  (let ((parts (delq nil
                     (list (and (stringp project)
                                (not (string-empty-p project))
                                project)
                           (and session-id (format "#%s" session-id))
                           (templedb-agent--clean-title title)))))
    (format "*Temple Agent: %s*"
            (if parts (string-join parts " ") "new"))))

(defun templedb-agent--retitle-buffer (&optional buf)
  "Rename BUF (default current) to match its session, and re-home it.
Also re-checks its layout, so the buffer's name and the layout holding it
stay consistent. Idempotent."
  (with-current-buffer (or buf (current-buffer))
    (when (and (derived-mode-p 'templedb-agent-mode)
               (not templedb-agent--buffer-name-pinned))
      (let ((want (templedb-agent--buffer-name templedb-agent--project
                                               templedb-agent--session-id
                                               templedb-agent--session-title)))
        (unless (equal want (buffer-name))
          ;; UNIQUE, not an error: two sessions on one project with the
          ;; same first message is unlikely but not impossible, and a
          ;; `<2>' suffix beats refusing to open the buffer.
          (rename-buffer want t)))
      (templedb-agent--perspective-sync))))

;;; Layouts (persp-mode perspectives)

(defun templedb-agent--persp-active-p ()
  "Non-nil when we can and should put agent buffers in layouts."
  (and templedb-agent-perspectives
       (bound-and-true-p persp-mode)
       (fboundp 'persp-add-new)
       (fboundp 'persp-add-buffer)
       (fboundp 'persp-get-by-name)))

(defun templedb-agent--perspective-name (&optional project session-id)
  "Layout name for a session on PROJECT with SESSION-ID, or nil.
Nil means \"nothing to claim this buffer yet\" — either layouts are off,
or the part of the identity this scope names is still unknown."
  (when (templedb-agent--persp-active-p)
    (let ((p templedb-agent-perspective-prefix))
      (pcase templedb-agent-perspectives
        ('fleet (concat p templedb-agent-perspective-fleet-name))
        ('session (and session-id (format "%sagent#%s" p session-id)))
        ('project (and (stringp project)
                       (not (string-empty-p project))
                       (concat p project)))
        (_ nil)))))

(defun templedb-agent--persp-real-p (obj)
  "Non-nil if OBJ is an actual perspective that can hold a buffer.

persp-mode answers with the `:nil' sentinel — which is truthy — for both
the nil perspective and for a name it has never heard of. So an
`or'-style existence test \"finds\" a perspective, skips creating the
real one, and then `persp-add-buffer' signals `wrong-type-argument'.
Worse, `persp-remove-buffer' on the nil perspective can kill the buffer
outright. Everything here is gated on this predicate for both reasons."
  (if (fboundp 'perspective-p)
      (perspective-p obj)
    (and obj (not (keywordp obj)))))

(defun templedb-agent--perspective-ensure (name)
  "Return the perspective called NAME, creating it if it does not exist."
  (let ((existing (persp-get-by-name name)))
    (if (templedb-agent--persp-real-p existing)
        existing
      (persp-add-new name))))

(defun templedb-agent--perspective-enter (name)
  "Switch this frame to layout NAME, creating it if needed. Return NAME.
Called *before* the session buffer is created so the buffer is born in
the right layout rather than being moved out of the wrong one."
  (when (and name templedb-agent-perspective-switch)
    (condition-case err
        (progn
          (templedb-agent--perspective-ensure name)
          (if (fboundp 'persp-frame-switch)
              (persp-frame-switch name)
            (persp-switch name))
          name)
      (error
       (message "Temple Agent: could not enter layout %s (%s)"
                name (error-message-string err))
       nil))))

(defun templedb-agent--perspective-claim (buf name)
  "Make layout NAME the one holding BUF, and the only one.
Removing BUF from the other layouts is the point: a buffer left in the
layout it was created in shows up there forever, which is the clutter
this is meant to end. The nil perspective is never touched — removing
from it can kill the buffer outright."
  (when (and name (buffer-live-p buf) (templedb-agent--persp-active-p))
    (condition-case err
        (let ((target (templedb-agent--perspective-ensure name)))
          (persp-add-buffer buf target nil nil)
          (when (and (fboundp 'persp-remove-buffer)
                     (fboundp 'persp-persps)
                     (fboundp 'persp-name))
            (dolist (other (persp-persps))
              (when (and (templedb-agent--persp-real-p other)
                         (not (equal (persp-name other) name))
                         (or (not (fboundp 'persp-contain-buffer-p))
                             (persp-contain-buffer-p buf other)))
                (persp-remove-buffer buf other nil nil))))
          (with-current-buffer buf
            (setq templedb-agent--perspective name))
          name)
      (error
       (message "Temple Agent: could not file %s into layout %s (%s)"
                (buffer-name buf) name (error-message-string err))
       nil))))

(defun templedb-agent--perspective-sync (&optional buf)
  "Claim BUF (default current) for the layout its identity now implies.
A no-op until something changes, so the identity arriving in pieces — a
project on open, an id from `session.create' — costs at most one claim."
  (with-current-buffer (or buf (current-buffer))
    (let ((name (templedb-agent--perspective-name
                 templedb-agent--project templedb-agent--session-id)))
      (when (and name (not (equal name templedb-agent--perspective)))
        (templedb-agent--perspective-claim (current-buffer) name)))))

(defun templedb-agent--perspective-fleet-view (buf)
  "File a fleet view — roster, manager, overseer — into the agents layout.
Only under `fleet' scope, where that layout *is* the fleet view. Under
`project' scope the roster spans every project and belongs to no single
layout, so it is left wherever you summoned it."
  (when (eq templedb-agent-perspectives 'fleet)
    (templedb-agent--perspective-claim buf (templedb-agent--perspective-name))))

;;;###autoload
(defun templedb-agent-rename-buffers ()
  "Retitle every live agent buffer and file it into its layout.

For buffers that predate descriptive naming, or were opened by id (where
`session.open' is the only thing that knows the project), the project and
title are filled in from `ai agent fleet --json' first. Run this after
\\[templedb-agent-reload-from-checkout] to fix up a fleet that is already
on screen."
  (interactive)
  (let* ((payload
          ;; From a temp buffer so the roster's buffer-local project
          ;; filter cannot narrow the lookup, and with no recency window:
          ;; a buffer open on a six-week-old session still wants its name.
          (with-temp-buffer
            (let ((templedb-agent-roster-recent-days nil))
              (templedb-agent--roster-fetch))))
         (rows (append (alist-get 'rows payload) nil))
         (renamed 0))
    (dolist (buf (buffer-list))
      (with-current-buffer buf
        ;; An overseer buffer that predates the pin is still the overseer,
        ;; and `templedb-agent-roster-chat' still finds it by this name —
        ;; renaming it here would strand it and start a second one.
        (when (equal (buffer-name) templedb-agent--overseer-buffer)
          (setq templedb-agent--buffer-name-pinned t))
        (when (and (derived-mode-p 'templedb-agent-mode)
                   (not templedb-agent--buffer-name-pinned))
          (when-let* ((id templedb-agent--session-id)
                      (row (cl-find id rows
                                    :key (lambda (r) (alist-get 'id r))
                                    :test #'equal)))
            (when-let ((slug (alist-get 'project_slug row)))
              (setq templedb-agent--project slug))
            (unless templedb-agent--session-title
              (setq templedb-agent--session-title (alist-get 'title row))))
          (let ((before (buffer-name)))
            (templedb-agent--retitle-buffer)
            (unless (equal before (buffer-name))
              (cl-incf renamed))))))
    (message "Temple Agent: %d buffer%s renamed%s"
             renamed (if (= renamed 1) "" "s")
             (if (templedb-agent--persp-active-p)
                 (format "; layouts by %s" templedb-agent-perspectives)
               ""))))

;;;; Session management

(defun templedb-agent--project-slugs ()
  "Get list of project slugs."
  (condition-case nil
      (let ((output (with-temp-buffer
                      (call-process templedb-agent-executable nil t nil
                                    "project" "list")
                      (buffer-string))))
        (let (slugs)
          (dolist (line (split-string output "\n" t))
            (when (string-match "^\\([a-zA-Z0-9_-]+\\)" (string-trim line))
              (push (match-string 1 (string-trim line)) slugs)))
          (nreverse slugs)))
    (error nil)))

(defun templedb-agent--resume-candidate (project)
  "Return PROJECT's most recent session worth offering to resume, or nil.
Skips sessions already open in a buffer, sessions with a run in flight,
and scheduled `task:' runs. The most recently updated session is
otherwise often the agent you launched a moment ago."
  (when-let ((rows (with-temp-buffer
                     (when (equal 0 (call-process
                                     templedb-agent-executable nil '(t nil) nil
                                     "--json" "ai" "agent" "sessions"
                                     "--project" project
                                     "--min-msgs" "1" "--limit" "20"))
                       (goto-char (point-min))
                       (ignore-errors (json-read))))))
    (cl-find-if
     (lambda (row)
       (and (member (alist-get 'status row) '("waiting" "interrupted"))
            (not (string-prefix-p "task:" (or (alist-get 'title row) "")))
            (not (templedb-agent--session-buffer (alist-get 'id row)))))
     (append rows nil))))

(defun templedb-agent--do-create-session (buf)
  "Create a new session in BUF."
  (templedb-agent--send
   "session.create"
   ;; `model' is sent only when one is chosen: the protocol passes it
   ;; straight to `create_session', and a nil there is what lets each
   ;; provider apply its own default. It was never sent at all before,
   ;; which is why `agent_sessions.model' was NULL on 560 rows.
   (append
    `((provider . ,templedb-agent--provider)
      (project . ,templedb-agent--project))
    (when (or templedb-agent--model templedb-agent-default-model)
      `((model . ,(or templedb-agent--model
                      templedb-agent-default-model)))))
   (lambda (result)
     (when (buffer-live-p buf)
       (with-current-buffer buf
         (setq templedb-agent--session-id (alist-get 'id result))
         (templedb-agent--retitle-buffer)
         (templedb-agent--render-buffer)
         (templedb-agent--set-now "Ready")
         (templedb-agent--show-prompt)
         (message "Temple Agent session %d created"
                  templedb-agent--session-id))))))

(defun templedb-agent--do-open-session (buf session-id)
  "Open existing session SESSION-ID in BUF."
  (setq templedb-agent--session-id session-id)
  (templedb-agent--send
   "session.open"
   `((session_id . ,session-id))
   (lambda (result)
     (when (buffer-live-p buf)
       (with-current-buffer buf
         (let ((session (alist-get 'session result))
               (messages (alist-get 'messages result))
               (events-by-run (alist-get 'events_by_run result))
               (notes (alist-get 'notes result))
               (sections (alist-get 'sections result)))
           (setq templedb-agent--project
                 (or (alist-get 'project_slug session) templedb-agent--project))
           (setq templedb-agent--session-title
                 (or (alist-get 'title session) templedb-agent--session-title))
           (setq templedb-agent--provider (alist-get 'provider_name session))
           (setq templedb-agent--status (alist-get 'status session))
           (templedb-agent--retitle-buffer)
           (templedb-agent--render-buffer)
           (when messages
             (templedb-agent--restore-conversation messages events-by-run))
           (when notes
             (when-let ((g (alist-get 'goal_org notes)))
               (templedb-agent--set-section-text "Goal" g))
             (when-let ((n (alist-get 'notes_org notes)))
               (templedb-agent--set-section-text "Notes" n))
             (when-let ((s (alist-get 'scratch_org notes)))
               (templedb-agent--set-section-text "Scratch" s)))
           (templedb-agent--restore-sections sections)
           (templedb-agent--show-prompt)
           (message "Temple Agent session %d resumed" session-id)))))))

(defun templedb-agent--restore-sections (sections)
  "Rehydrate agent-writable sections from the SECTIONS alist returned by
`session.open'. Populates the per-category state lists and re-renders.
Dynamic sections are re-created via `--ensure-dynamic-section' so their
anchors show up in the buffer."
  (when sections
    (let ((entries-to-plist
           (lambda (raw)
             ;; alist coming over JSON — turn each entry into a plist.
             (mapcar (lambda (e)
                       (list :id (or (alist-get 'id e) "")
                             :text (or (alist-get 'text e) "")
                             :refs (append (alist-get 'refs e) nil)
                             :priority (when-let ((p (alist-get 'priority e)))
                                         (intern (if (symbolp p) (symbol-name p) p)))
                             :done (alist-get 'done e)
                             :answered (alist-get 'answered e)
                             :answer (alist-get 'answer e)
                             :rationale (alist-get 'rationale e)
                             :alternatives (append (alist-get 'alternatives e) nil)
                             :status (when-let ((s (alist-get 'status e)))
                                       (intern (if (symbolp s) (symbol-name s) s)))
                             :supersede-reason (alist-get 'supersede_reason e)
                             :replacement (alist-get 'replacement e)
                             :supports (alist-get 'supports e)
                             :strength (alist-get 'strength e)
                             :active (alist-get 'active e)
                             :retract-reason (alist-get 'retract_reason e)
                             :timestamp (alist-get 'timestamp e)))
                     (append raw nil)))))
      (when-let ((f (alist-get 'findings sections)))
        (setq templedb-agent--findings (funcall entries-to-plist f))
        (templedb-agent--rerender-findings))
      (when-let ((ds (alist-get 'decisions sections)))
        (setq templedb-agent--decisions (funcall entries-to-plist ds))
        (templedb-agent--rerender-decisions))
      (when-let ((es (alist-get 'evidence sections)))
        (setq templedb-agent--evidence (funcall entries-to-plist es))
        (templedb-agent--rerender-evidence))
      (when-let ((tds (alist-get 'todo sections)))
        (setq templedb-agent--todos (funcall entries-to-plist tds))
        (templedb-agent--rerender-todos))
      (when-let ((qs (alist-get 'open-questions sections)))
        (setq templedb-agent--open-questions (funcall entries-to-plist qs))
        (templedb-agent--rerender-questions))
      ;; Dynamic sections: keys look like `dynamic:NAME'. Emacs receives
      ;; them as symbols/strings depending on JSON decoding; handle both.
      (dolist (pair sections)
        (let* ((key (car pair))
               (key-str (if (symbolp key) (symbol-name key) key)))
          (when (and (stringp key-str) (string-prefix-p "dynamic:" key-str))
            (let ((name (substring key-str (length "dynamic:")))
                  (entries (funcall entries-to-plist (cdr pair))))
              (templedb-agent--ensure-dynamic-section name)
              (let ((p (assoc name templedb-agent--dynamic-sections)))
                (setcdr p entries))
              (templedb-agent--rerender-dynamic name))))))))

(defun templedb-agent--set-section-text (heading text)
  "Set the text content of an Org section by HEADING name."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start
                     (templedb-agent--section-id heading))))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (let ((inhibit-read-only t))
          (delete-region start end)
          (goto-char start)
          (insert text "\n\n"))))))

(defun templedb-agent--wait-and-create-session (buf &optional attempts)
  "Wait for the agent process to be ready, then create a session.
Delegates the request itself to `templedb-agent--do-create-session'.
The two were byte-identical copies of the same `session.create' call,
which is how the model parameter came to be added to one of them and not
the other — the bug that fix is for is exactly this shape."
  (let ((n (or attempts 0)))
    (if (and (buffer-live-p buf)
             (with-current-buffer buf
               (and templedb-agent--process
                    (process-live-p templedb-agent--process))))
        (with-current-buffer buf
          (templedb-agent--do-create-session buf))
      (if (< n 10)
          (run-at-time 0.2 nil
                       (lambda ()
                         (templedb-agent--wait-and-create-session buf (1+ n))))
        (when (buffer-live-p buf)
          (with-current-buffer buf
            (templedb-agent--set-now "Failed to start agent process")))))))

(defvar templedb-agent--openrouter-models nil
  "Cached `ai agent models --json' ids. Nil until the first lookup.")

(defun templedb-agent--openrouter-models (&optional refresh)
  "Model ids available on OpenRouter, cached for the Emacs session.
REFRESH re-fetches. Cached because the call is a ~900 KB HTTP round trip
through the CLI and the catalogue does not move inside one sitting, and
because `completing-read' would otherwise pay for it on every keystroke
of a `completing-read-function' that re-filters eagerly."
  (when (or refresh (null templedb-agent--openrouter-models))
    (setq templedb-agent--openrouter-models
          (let ((json (with-temp-buffer
                        (if (zerop (call-process
                                    templedb-agent-executable nil t nil
                                    "--json" "ai" "agent" "models"))
                            (buffer-string)
                          ""))))
            (and (not (string-empty-p json))
                 (condition-case nil
                     (mapcar (lambda (m) (alist-get 'id m))
                             (append (json-read-from-string json) nil))
                   (error nil))))))
  templedb-agent--openrouter-models)

;;;###autoload
(defun templedb-agent-new-openrouter (project model)
  "Start a Temple Agent session for PROJECT on a non-Claude MODEL.
Completes MODEL against OpenRouter's live catalogue; with a prefix
argument, re-fetches it first.

This provider has NO tools — it can read the conversation and answer,
but it cannot run commands, read files or query the database. Use it for
a second opinion, for triaging a long paste, or for the models that have
no CLI of their own; use `templedb-agent-new' when the agent has to do
something."
  (interactive
   (let* ((project (completing-read "Project: "
                                    (templedb-agent--project-slugs) nil nil))
          (models (templedb-agent--openrouter-models current-prefix-arg)))
     (unless models
       (user-error
        "Could not read the OpenRouter catalogue — try `templedb ai agent models'"))
     (list project (completing-read "Model: " models nil t))))
  (templedb-agent--perspective-enter
   (templedb-agent--perspective-name project nil))
  ;; A new buffer, never an existing one: a second launch before the first
  ;; had its id used to take over the first one's buffer.
  (let ((buf (generate-new-buffer (templedb-agent--buffer-name project))))
    (switch-to-buffer buf)
    (templedb-agent-mode)
    (setq templedb-agent--project project)
    (setq templedb-agent--projects (list project))
    (setq templedb-agent--context-config nil)
    (templedb-agent--ensure-context-config project)
    (setq templedb-agent--provider "openrouter")
    (setq templedb-agent--model model)
    (templedb-agent--render-buffer)
    (templedb-agent--set-now (format "Starting %s (no tools)..." model))
    (templedb-agent--start-process)
    ;; No resume offer, unlike `templedb-agent-new': the project's most
    ;; recent session is almost always a claude-code one. Resuming it
    ;; here would silently ignore the model just chosen and hand back a different provider's conversation.
    (templedb-agent--wait-and-create-session buf)))

(defun templedb-agent--providers ()
  "Enabled provider names, as the DB has them.
Read rather than hardcoded so a provider row added by a migration shows
up without an Emacs change."
  (or (with-temp-buffer
        (when (zerop (call-process templedb-agent-executable nil t nil
                                   "--json" "ai" "agent" "providers"))
          (condition-case nil
              (mapcar (lambda (p) (alist-get 'name p))
                      (append (json-read-from-string (buffer-string)) nil))
            (error nil))))
      ;; The CLI may predate `ai agent providers' (it needs a rebuild),
      ;; so fall back to the names that have existed since 073 plus the
      ;; one this file knows about.
      '("claude-code" "openrouter" "fake")))

(defun templedb-agent--read-provider-and-model ()
  "Prompt for a provider and a model, returning (PROVIDER MODEL).
MODEL is nil when the user accepts the provider's default."
  (let* ((provider (completing-read
                    "Provider: " (templedb-agent--providers) nil t
                    templedb-agent-default-provider))
         (models (templedb-agent--models-for-provider provider))
         (model (completing-read
                 (format "Model (empty = %s default): " provider)
                 (or models '()) nil nil)))
    (list provider (and (not (string-empty-p model)) model))))

;;;###autoload
(defun templedb-agent-new (project &optional provider model)
  "Start a new Temple Agent session for PROJECT.
If PROJECT has a recent session, offers to resume it.

With a prefix argument, also prompts for PROVIDER and MODEL — the way
to start a session on a non-Claude model without leaving this command.
Note that a tool-less provider such as `openrouter' cannot edit or run
anything; `templedb-agent-new-openrouter' says so in its own docstring
and skips the resume offer, which is usually what you want."
  (interactive
   (append
    (list (completing-read "Project: " (templedb-agent--project-slugs) nil nil))
    (when current-prefix-arg (templedb-agent--read-provider-and-model))))
  ;; Offer to resume here, inside the command, and only when no provider
  ;; or model was asked for (the old session carries its own). The offer
  ;; used to arrive from the process filter a second or so later, by which
  ;; time you were typing `SPC a T A n' again: SPC answered it "yes", and
  ;; C-g left a buffer that never got a session.
  (let ((prior (and (not (or provider model))
                    (templedb-agent--resume-candidate project))))
    (if (and prior
             (y-or-n-p (format "Resume session #%d (%s)? "
                               (alist-get 'id prior)
                               (or (templedb-agent--clean-title
                                    (alist-get 'title prior))
                                   "untitled"))))
        (templedb-agent-open (alist-get 'id prior))
      (templedb-agent--new-session project provider model))))

(defvar templedb-agent--isolation nil
  "Let-bound (VCS-SESSION-ID . WORKSPACE) for a session being created.")

(defun templedb-agent--new-session (project provider model)
  "Create a buffer, process and session for PROJECT. Never prompts."
  ;; Enter the layout first so the buffer is born in it. The name is the
  ;; project alone for now; `--retitle-buffer' adds the id and the title
  ;; as the session acquires them.
  (templedb-agent--perspective-enter
   (templedb-agent--perspective-name project nil))
  ;; A new buffer, never an existing one: a second launch before the first
  ;; had its id used to take over the first one's buffer.
  (let ((buf (generate-new-buffer (templedb-agent--buffer-name project))))
    (switch-to-buffer buf)
    (templedb-agent-mode)
    (setq templedb-agent--project project)
    (setq templedb-agent--projects (list project))
    (setq templedb-agent--context-config nil)
    (templedb-agent--ensure-context-config project)
    (setq templedb-agent--provider (or provider
                                       templedb-agent-default-provider))
    (setq templedb-agent--model model)
    (templedb-agent--render-buffer)
    (templedb-agent--set-now
     (if model (format "Starting %s on %s..." templedb-agent--provider model)
       "Starting agent..."))
    (templedb-agent--show-prompt)
    ;; Before the process starts: it inherits the vcs session id.
    (when templedb-agent--isolation
      (setq templedb-agent--vcs-session-id (car templedb-agent--isolation)
            templedb-agent--workspace (cdr templedb-agent--isolation)))
    (templedb-agent--start-process)
    (templedb-agent--wait-and-create-session buf)))

(defun templedb-agent--wait-and-open-session (buf session-id &optional attempts)
  "Wait for the agent process, then open a session."
  (let ((n (or attempts 0)))
    (if (and (buffer-live-p buf)
             (with-current-buffer buf
               (and templedb-agent--process
                    (process-live-p templedb-agent--process))))
        (with-current-buffer buf
          (templedb-agent--send
           "session.open"
           `((session_id . ,session-id))
           (lambda (result)
             (when (buffer-live-p buf)
               (with-current-buffer buf
                 (let ((session (alist-get 'session result))
                       (messages (alist-get 'messages result))
                       (events-by-run (alist-get 'events_by_run result))
                       (notes (alist-get 'notes result))
                       (sections (alist-get 'sections result)))
                   (setq templedb-agent--project
                         (or (alist-get 'project_slug session) ""))
                   (setq templedb-agent--session-title
                         (or (alist-get 'title session)
                             templedb-agent--session-title))
                   (setq templedb-agent--provider
                         (alist-get 'provider_name session))
                   (setq templedb-agent--status
                         (alist-get 'status session))
                   (templedb-agent--retitle-buffer)
                   (templedb-agent--render-buffer)
                   (when messages
                     (templedb-agent--restore-conversation messages events-by-run))
                   (when notes
                     (when-let ((g (alist-get 'goal_org notes)))
                       (templedb-agent--set-section-text "Goal" g))
                     (when-let ((n (alist-get 'notes_org notes)))
                       (templedb-agent--set-section-text "Notes" n))
                     (when-let ((s (alist-get 'scratch_org notes)))
                       (templedb-agent--set-section-text "Scratch" s)))
                   (templedb-agent--restore-sections sections)
                   (templedb-agent--show-prompt)
                   (message "Temple Agent session %d opened (%s)"
                            session-id (alist-get 'status session))))))))
      (if (< n 10)
          (run-at-time 0.2 nil
                       (lambda ()
                         (templedb-agent--wait-and-open-session buf session-id (1+ n))))
        (when (buffer-live-p buf)
          (with-current-buffer buf
            (templedb-agent--set-now "Failed to start agent process")))))))

;;;###autoload
(defun templedb-agent-open (session-id)
  "Open an existing Temple Agent session by SESSION-ID."
  (interactive "nSession ID: ")
  (if-let ((open (templedb-agent--roster-session-buffer session-id)))
      ;; A second buffer would mean a second process on one conversation.
      (switch-to-buffer open)
    (templedb-agent--open-session session-id)))

(defun templedb-agent--open-session (session-id)
  "Open SESSION-ID in a buffer with a process of its own."
  ;; All we know here is the id, so the project-scoped layout cannot be
  ;; named yet — `session.open' brings the project back and
  ;; `--retitle-buffer' files the buffer then.
  (templedb-agent--perspective-enter
   (templedb-agent--perspective-name nil session-id))
  (let* ((buf-name (templedb-agent--buffer-name nil session-id))
         (buf (or (templedb-agent--session-buffer session-id)
                  (get-buffer-create buf-name))))
    (switch-to-buffer buf)
    (templedb-agent-mode)
    (setq templedb-agent--session-id session-id)
    (templedb-agent--render-buffer)
    (templedb-agent--set-now "Loading session...")
    (templedb-agent--show-prompt)
    (templedb-agent--start-process)
    (templedb-agent--wait-and-open-session buf session-id)))

;;;; Roster — the fleet triage view
;;
;; One buffer for every session you have in flight, bucketed by who is
;; blocked: NEEDS INPUT (the agent is stopped, waiting on you), WORKING,
;; NEEDS ATTENTION (failed or interrupted), DONE (your turn) and IDLE.
;;
;; Buckets, reasons and the stall heuristic all come from
;; `templedb ai agent fleet --json' so that the CLI, this buffer and the
;; GUI cannot drift into three different opinions about what "needs input"
;; means. This buffer therefore needs no `ai agent serve' process of its
;; own — it is a reader. Only the actions that talk to a session (reply,
;; resume) spawn or reuse that session's process.

(defcustom templedb-agent-roster-refresh-interval 5
  "Seconds between roster auto-refreshes, or nil to refresh only on `g'.
The timer skips work unless the roster buffer is actually displayed in a
window, so a buried roster costs nothing."
  :type '(choice (const :tag "Manual only" nil) integer)
  :group 'templedb-agent)

(defcustom templedb-agent-roster-recent-days 14
  "Only show sessions touched within this many days.
Set to nil for all history — expect a long IDLE section."
  :type '(choice (const :tag "All" nil) integer)
  :group 'templedb-agent)

(defcustom templedb-agent-roster-idle-days nil
  "Days a finished session stays in DONE before ageing into IDLE.

nil leaves the CLI default (2). That default means a row that is your
turn demotes into IDLE after 48 hours, landing in the same bucket as a
session nobody has touched in a month — so work waiting on you becomes
indistinguishable from work abandoned, and the cheap move is to open a
new session rather than answer the old one. Set this to 7 to give
yourself a work week."
  :type '(choice (const :tag "CLI default (2)" nil) integer)
  :group 'templedb-agent)

(defface templedb-agent-roster-needs-input-face
  '((t :inherit warning :weight bold))
  "Face for the NEEDS INPUT bucket."
  :group 'templedb-agent)

(defface templedb-agent-roster-working-face
  '((t :inherit success))
  "Face for the WORKING bucket."
  :group 'templedb-agent)

(defface templedb-agent-roster-attention-face
  '((t :inherit error))
  "Face for the NEEDS ATTENTION bucket."
  :group 'templedb-agent)

(defface templedb-agent-roster-idle-face
  '((t :inherit shadow))
  "Face for the IDLE bucket."
  :group 'templedb-agent)

(defconst templedb-agent--roster-buckets
  '(("needs_input" "NEEDS INPUT"      templedb-agent-roster-needs-input-face)
    ("working"     "WORKING"          templedb-agent-roster-working-face)
    ("attention"   "NEEDS ATTENTION"  templedb-agent-roster-attention-face)
    ("done"        "DONE · your turn" default)
    ("idle"        "IDLE"             templedb-agent-roster-idle-face))
  "Bucket id, heading and face, in render order.
Order matches `FLEET_BUCKET_ORDER' in `src/agent/store.py'.")

(defvar templedb-agent--roster-timer nil
  "The single repeating roster refresh timer, or nil.")

(defvar-local templedb-agent--roster-project nil
  "Project slug the roster is filtered to, or nil for all.")

(defvar-local templedb-agent--roster-filter nil
  "Substring the roster is filtered to, or nil.")

(defvar-local templedb-agent--roster-collapsed nil
  "List of bucket ids rendered as a count-only one-liner.")

(defvar-local templedb-agent--roster-counts nil
  "Alist of (bucket-id . count) from the last fetch.")

(defconst templedb-agent--roster-buffer "*Temple Agent Roster*")

(defvar templedb-agent-roster-mode-map
  (let ((map (make-sparse-keymap)))
    (set-keymap-parent map special-mode-map)
    (define-key map (kbd "RET") #'templedb-agent-roster-open)
    (define-key map (kbd "n")   #'templedb-agent-roster-next)
    (define-key map (kbd "p")   #'templedb-agent-roster-previous)
    (define-key map (kbd "c")   #'templedb-agent-roster-reply)
    (define-key map (kbd "a")   #'templedb-agent-roster-answer)
    (define-key map (kbd "d")   #'templedb-agent-roster-dispatch)
    (define-key map (kbd "r")   #'templedb-agent-roster-resume)
    (define-key map (kbd "k")   #'templedb-agent-roster-kill)
    (define-key map (kbd "K")   #'templedb-agent-roster-reap)
    (define-key map (kbd "X")   #'templedb-agent-roster-expire-asks)
    (define-key map (kbd "P")   #'templedb-agent-roster-filter-project)
    (define-key map (kbd "/")   #'templedb-agent-roster-filter)
    (define-key map (kbd "TAB") #'templedb-agent-roster-toggle-bucket)
    (define-key map (kbd "g")   #'templedb-agent-roster-refresh)
    (define-key map (kbd "G")   #'templedb-agent-roster-toggle-auto-refresh)
    (define-key map (kbd "!")   #'templedb-agent-roster-next-attention)
    (define-key map (kbd "C")   #'templedb-agent-roster-chat)
    (define-key map (kbd "?")   #'templedb-agent-roster-guide)
    map)
  "Keymap for `templedb-agent-roster-mode'.
Under evil these are the fallback: six of them (n k K / g G) name keys
evil's motion state also binds, and a state map outranks the major-mode
map, so those are dead in a vim-style config.  See
`templedb-agent--roster-evil-setup' for the aliases that take over
there.  Both sets stay bound: this map is what a holy-mode or
emacs-state user gets, and it is what the mode's docstring shows.")

;; Evil puts `special-mode' derivatives in motion state, whose state map
;; sits in `emulation-mode-map-alists' and so wins over this buffer's
;; major-mode map.  The collisions are k (previous-line), K (lookup),
;; n (search-next), / (search-forward), g (the gg/gj/g0 prefix) and
;; G (goto-line) — everything else in the roster map falls through,
;; which is why RET and TAB worked while k silently moved the cursor.
;;
;; Vim motion wins: none of the six are stolen back.  Instead each
;; shadowed command gets a second key that motion state leaves alone,
;; via an auxiliary map that outranks the state maps.  The whole roster
;; map is re-declared rather than just the six, because normal state
;; binds c/d/r/a/p/x as operators — a roster buffer that ever lands in
;; normal state would otherwise lose almost every binding, not six.
(declare-function evil-define-key* "evil-core" (state keymap key def &rest bindings))
(declare-function evil-normalize-keymaps "evil-core" (&optional state))

(defun templedb-agent--roster-evil-setup ()
  "Bind the roster's commands to keys evil's motion state leaves free."
  (dolist (b '(("RET"  templedb-agent-roster-open)
               ("C-n"  templedb-agent-roster-next)          ; was n
               ("C-p"  templedb-agent-roster-previous)
               ("p"    templedb-agent-roster-previous)
               ("c"    templedb-agent-roster-reply)
               ("a"    templedb-agent-roster-answer)
               ("d"    templedb-agent-roster-dispatch)
               ("r"    templedb-agent-roster-resume)
               ("x"    templedb-agent-roster-kill)          ; was k
               ("R"    templedb-agent-roster-reap)          ; was K
               ("X"    templedb-agent-roster-expire-asks)
               ("P"    templedb-agent-roster-filter-project)
               ("s"    templedb-agent-roster-filter)        ; was /
               ("TAB"  templedb-agent-roster-toggle-bucket)
               ("g r"  templedb-agent-roster-refresh)       ; was g
               ("g A"  templedb-agent-roster-toggle-auto-refresh) ; was G
               ("!"    templedb-agent-roster-next-attention)
               ("C"    templedb-agent-roster-chat)
               ("g ?"  templedb-agent-roster-guide)         ; ? is evil search
               ("q"    quit-window)))
    (evil-define-key* '(motion normal) templedb-agent-roster-mode-map
                      (kbd (nth 0 b)) (nth 1 b))))

(with-eval-after-load 'evil
  (templedb-agent--roster-evil-setup))

(define-derived-mode templedb-agent-roster-mode special-mode "TAgent-Roster"
  "Major mode for the Temple Agent roster.

\\{templedb-agent-roster-mode-map}"
  (setq truncate-lines t)
  ;; Picks up the auxiliary map above — including after a bare
  ;; `load-file' of this file over a live roster buffer, where evil's own
  ;; `after-change-major-mode-hook' normalisation never re-runs.
  (when (fboundp 'evil-normalize-keymaps)
    (evil-normalize-keymaps))
  (add-hook 'kill-buffer-hook #'templedb-agent--roster-stop-timer nil t))

;;; Data

(defun templedb-agent--roster-fetch ()
  "Return the parsed `ai agent fleet --json' payload, or nil on failure.
Must be called from the roster buffer: the project filter is buffer-local
and `with-temp-buffer' below would not see it."
  (let ((args (append (list "--json" "ai" "agent" "fleet")
                      (when templedb-agent-roster-recent-days
                        (list "--recent-days"
                              (number-to-string
                               templedb-agent-roster-recent-days)))
                      (when templedb-agent-roster-idle-days
                        (list "--idle-days"
                              (number-to-string
                               templedb-agent-roster-idle-days)))
                      (when templedb-agent--roster-project
                        (list "--project" templedb-agent--roster-project)))))
    (with-temp-buffer
      (when (zerop (apply #'call-process templedb-agent-executable
                          nil t nil args))
        (condition-case nil
            (json-read-from-string (buffer-string))
          (error nil))))))

(defun templedb-agent--roster-row-matches-p (row)
  "Non-nil if ROW passes the buffer's substring filter."
  (or (null templedb-agent--roster-filter)
      (let ((needle (downcase templedb-agent--roster-filter)))
        (cl-some (lambda (field)
                   (let ((v (alist-get field row)))
                     (and (stringp v)
                          (string-match-p (regexp-quote needle) (downcase v)))))
                 '(title project_slug reason status)))))

;;; Rendering

(defun templedb-agent--roster-row-line (row)
  "Return the display text for ROW, carrying its data as text properties.
A running session gets a second line saying what it is doing: beside the
title it would run off the window, and the time is at its end."
  (let* ((id (alist-get 'id row))
         (step (and (equal (alist-get 'bucket row) "working")
                    (alist-get 'step row)))
         (title (replace-regexp-in-string
                 "[\n\t]+" " " (or (alist-get 'title row) "(untitled)")))
         (badges (string-join
                  (delq nil
                        (list (templedb-agent--roster-badge "F" (alist-get 'findings row))
                              (templedb-agent--roster-badge "T" (alist-get 'todos_open row))
                              (templedb-agent--roster-badge "Q" (alist-get 'questions_open row))))
                  " "))
         (reason (concat (or (alist-get 'reason row) "")
                         (if (eq (alist-get 'stalled row) t) "  ⚠ stalled" "")))
         (line (format "  %-5s %-14s %4s  %-44s %s%s"
                       (format "#%s" id)
                       (or (alist-get 'project_slug row) "-")
                       (or (alist-get 'age_label row) "")
                       (truncate-string-to-width title 44 nil nil "…")
                       (if step "" reason)
                       (if (string-empty-p badges) "" (concat "  " badges)))))
    (concat
     (propertize line
                 'templedb-session-id id
                 'templedb-roster-row row)
     (when step
       (propertize (concat "\n        ◐ " reason)
                   'face (if (eq (alist-get 'stalled row) t) 'warning
                           'mode-line-emphasis)
                   'templedb-roster-step-of row)))))

(defun templedb-agent--roster-badge (letter n)
  "Return \"LETTER:N\" when N is a positive count, else nil."
  (and (numberp n) (> n 0) (format "%s:%d" letter n)))

(defun templedb-agent--roster-count (counts bucket)
  "Return BUCKET's numeric count from JSON alist COUNTS."
  (let ((value (alist-get (intern bucket) counts)))
    (if (numberp value) value 0)))

(defun templedb-agent--roster-summary-line (counts)
  "Return a compact fleet summary from COUNTS."
  (format "input %d · working %d · attention %d · done %d · idle %d · auto %s"
          (templedb-agent--roster-count counts "needs_input")
          (templedb-agent--roster-count counts "working")
          (templedb-agent--roster-count counts "attention")
          (templedb-agent--roster-count counts "done")
          (templedb-agent--roster-count counts "idle")
          (if templedb-agent--roster-timer
              (format "%ss" templedb-agent-roster-refresh-interval)
            "off")))

(defun templedb-agent--roster-render (payload)
  "Render PAYLOAD into the current buffer, preserving point by session id."
  (let* ((inhibit-read-only t)
         (was (templedb-agent--roster-session-at-point))
         (rows (cl-remove-if-not #'templedb-agent--roster-row-matches-p
                                 (append (alist-get 'rows payload) nil)))
         (counts (alist-get 'counts payload)))
    (setq templedb-agent--roster-counts counts)
    (erase-buffer)
    (insert (propertize
             (format "Temple Agent Roster%s%s\n"
                     (if templedb-agent--roster-project
                         (format "  [project: %s]" templedb-agent--roster-project) "")
                     (if templedb-agent--roster-filter
                         (format "  [filter: %s]" templedb-agent--roster-filter) ""))
             'face 'bold))
    ;; Keep the cockpit glanceable.  The full command reference lives behind
    ;; `?'; the roster itself should spend its vertical space on agents.
    (insert (propertize (concat (templedb-agent--roster-summary-line counts) "\n")
                        'face 'shadow))
    (insert (propertize
             (substitute-command-keys
              (concat "\\[templedb-agent-roster-open] open  "
                      "\\[templedb-agent-roster-reply] reply  "
                      "\\[templedb-agent-roster-answer] answer  "
                      "\\[templedb-agent-roster-dispatch] dispatch  "
                      "\\[templedb-agent-roster-next-attention] next action  "
                      "\\[templedb-agent-roster-guide] help\n\n"))
             'face 'shadow))
    (if (null rows)
        (insert "  No sessions match the current filters.\n")
      (dolist (spec templedb-agent--roster-buckets)
        (let* ((id (nth 0 spec))
               (heading (nth 1 spec))
               (face (nth 2 spec))
               (group (cl-remove-if-not
                       (lambda (r) (equal (alist-get 'bucket r) id)) rows))
               (collapsed (member id templedb-agent--roster-collapsed)))
          (when group
            (insert (propertize (format "%s  (%d)%s\n" heading (length group)
                                        (if collapsed "  …" ""))
                                'face face
                                'templedb-roster-bucket id))
            (unless collapsed
              (dolist (row group)
                (insert (templedb-agent--roster-row-line row) "\n")))
            (insert "\n")))))
    (goto-char (point-min))
    ;; Restore point to the same session rather than the same line number:
    ;; rows move between buckets constantly, which is the whole point.
    (if (and was (text-property-search-forward 'templedb-session-id was #'equal))
        (beginning-of-line)
      (templedb-agent-roster-next))))

;;; Point helpers

(defun templedb-agent--roster-session-at-point ()
  "Session id on the current line, or on the row this line belongs to, or nil."
  (alist-get 'id (templedb-agent--roster-row-at-point)))

(defun templedb-agent--roster-on-row-p ()
  "Non-nil on the first line of a session row, where movement should stop."
  (get-text-property (line-beginning-position) 'templedb-session-id))

(defun templedb-agent--roster-row-at-point ()
  "Full roster row alist for the current line, or nil."
  (or (get-text-property (line-beginning-position) 'templedb-roster-row)
      (get-text-property (line-beginning-position) 'templedb-roster-step-of)))

(defun templedb-agent--roster-require-session ()
  "Session id on the current line, or signal."
  (or (templedb-agent--roster-session-at-point)
      (user-error "No session on this line")))

(defun templedb-agent-roster-next ()
  "Move to the next session row."
  (interactive)
  (let ((start (point)))
    (forward-line 1)
    (while (and (not (eobp)) (not (templedb-agent--roster-on-row-p)))
      (forward-line 1))
    (unless (templedb-agent--roster-on-row-p)
      (goto-char start))))

(defun templedb-agent-roster-previous ()
  "Move to the previous session row."
  (interactive)
  (let ((start (point)))
    (forward-line -1)
    (while (and (not (bobp)) (not (templedb-agent--roster-on-row-p)))
      (forward-line -1))
    (unless (templedb-agent--roster-on-row-p)
      (goto-char start))))

(defun templedb-agent-roster-next-attention ()
  "Jump to the highest-priority session that needs a human.
Priority is NEEDS INPUT, NEEDS ATTENTION, then DONE · your turn.
WORKING and IDLE are deliberately skipped."
  (interactive)
  (let ((priority '("needs_input" "attention" "done"))
        found)
    (dolist (bucket priority)
      (unless found
        (goto-char (point-min))
        (while (and (not found) (not (eobp)))
          (let ((row (templedb-agent--roster-row-at-point)))
            (when (and row (equal (alist-get 'bucket row) bucket))
              (setq found (point))))
          (unless found (forward-line 1)))))
    (if found
        (progn (goto-char found) (beginning-of-line))
      (user-error "No session currently needs your attention"))))

;;; Refresh and the timer

(defun templedb-agent-roster-refresh ()
  "Re-fetch and re-render the roster."
  (interactive)
  (let ((buf (get-buffer templedb-agent--roster-buffer)))
    (when (buffer-live-p buf)
      (with-current-buffer buf
        (let ((payload (templedb-agent--roster-fetch)))
          (if payload
              (templedb-agent--roster-render payload)
            (let ((inhibit-read-only t))
              (erase-buffer)
              (insert "Could not read the roster.\n\n"
                      "`templedb --json ai agent fleet' failed — check that\n"
                      "the installed templedb has the `fleet' subcommand\n"
                      "(it needs a rebuild after the DB commit).\n"))))))))

(defun templedb-agent--roster-tick ()
  "Timer body: refresh only while the roster is on screen."
  (let ((buf (get-buffer templedb-agent--roster-buffer)))
    (cond
     ((not (buffer-live-p buf)) (templedb-agent--roster-stop-timer))
     ;; Never redraw under an open minibuffer: the user is mid-prompt, quite
     ;; possibly in one of our own `completing-read's over the row at point.
     ((active-minibuffer-window) nil)
     ((get-buffer-window buf t) (templedb-agent-roster-refresh)))))

(defun templedb-agent--roster-start-timer ()
  "Start the roster refresh timer if configured and not already running."
  (when (and templedb-agent-roster-refresh-interval
             (null templedb-agent--roster-timer))
    (setq templedb-agent--roster-timer
          (run-at-time templedb-agent-roster-refresh-interval
                       templedb-agent-roster-refresh-interval
                       #'templedb-agent--roster-tick))))

(defun templedb-agent--roster-stop-timer ()
  "Cancel the roster refresh timer."
  (when templedb-agent--roster-timer
    (cancel-timer templedb-agent--roster-timer)
    (setq templedb-agent--roster-timer nil)))

(defun templedb-agent-roster-toggle-auto-refresh ()
  "Toggle roster auto-refresh."
  (interactive)
  (if templedb-agent--roster-timer
      (progn (templedb-agent--roster-stop-timer)
             (message "Roster auto-refresh off"))
    (templedb-agent--roster-start-timer)
    (message "Roster auto-refresh every %ss"
             templedb-agent-roster-refresh-interval))
  (templedb-agent-roster-refresh))

;;; Filters

(defun templedb-agent-roster-filter-project (project)
  "Filter the roster to PROJECT, or clear with empty input."
  (interactive
   (list (completing-read "Project (empty = all): "
                          (templedb-agent--project-slugs) nil nil)))
  (setq templedb-agent--roster-project
        (and (not (string-empty-p project)) project))
  (templedb-agent-roster-refresh))

(defun templedb-agent-roster-filter (needle)
  "Filter roster rows by NEEDLE, or clear with empty input."
  (interactive (list (read-string "Filter (empty = clear): ")))
  (setq templedb-agent--roster-filter
        (and (not (string-empty-p needle)) needle))
  (templedb-agent-roster-refresh))

(defun templedb-agent-roster-toggle-bucket ()
  "Collapse or expand the bucket at point."
  (interactive)
  (let ((bucket (or (get-text-property (line-beginning-position)
                                       'templedb-roster-bucket)
                    (alist-get 'bucket (templedb-agent--roster-row-at-point)))))
    (unless bucket (user-error "No bucket on this line"))
    (setq templedb-agent--roster-collapsed
          (if (member bucket templedb-agent--roster-collapsed)
              (delete bucket templedb-agent--roster-collapsed)
            (cons bucket templedb-agent--roster-collapsed)))
    (templedb-agent-roster-refresh)))

;;; Actions

(defun templedb-agent-roster-open ()
  "Open the session on the current line in its own agent buffer."
  (interactive)
  (templedb-agent-open (templedb-agent--roster-require-session)))

(defun templedb-agent--roster-session-buffer (id)
  "Return a live agent buffer already serving session ID, or nil.
Reusing it matters: `templedb-agent-open' restarts the serve process,
which would cut off a run that is mid-flight."
  (cl-find-if
   (lambda (buf)
     (with-current-buffer buf
       (and (derived-mode-p 'templedb-agent-mode)
            (equal templedb-agent--session-id id)
            templedb-agent--process
            (process-live-p templedb-agent--process))))
   (buffer-list)))

(defun templedb-agent--session-buffer (id)
  "Return any live agent buffer whose session is ID, process or not.
By session-local state rather than by buffer name: names now carry the
project and title too, so there is no name to guess."
  (cl-find-if
   (lambda (buf)
     (with-current-buffer buf
       (and (derived-mode-p 'templedb-agent-mode)
            (equal templedb-agent--session-id id))))
   (buffer-list)))

(defun templedb-agent-roster-reply (text)
  "Send TEXT to the session on the current line without leaving the roster.
Reuses the session's existing buffer and process when there is one,
otherwise opens the session first. `templedb-agent-send' decides between
`message.send' and `message.queue', so replying to a session that is
still working queues the message as mid-run guidance."
  (interactive (list (read-string
                      (format "Reply to #%s: "
                              (templedb-agent--roster-require-session)))))
  (when (string-empty-p (string-trim text))
    (user-error "Nothing to send"))
  (let* ((id (templedb-agent--roster-require-session))
         (existing (templedb-agent--roster-session-buffer id)))
    (if existing
        (with-current-buffer existing
          (templedb-agent--fill-next-prompt text)
          (templedb-agent-send)
          (message "Sent to session #%s" id))
      (let ((roster (current-buffer)))
        (templedb-agent-open id)
        (templedb-agent--roster-send-when-ready (current-buffer) id text 0)
        (when (buffer-live-p roster)
          (message "Opening #%s to deliver the reply…" id))))))

(defun templedb-agent--roster-send-when-ready (buf id text attempts)
  "Wait for BUF to finish opening session ID, then send TEXT.
Polls rather than hooking the RPC callback so this stays independent of
`templedb-agent-open''s internals. Gives up after ~10s."
  (cond
   ((> attempts 40)
    (message "Session #%s did not open in time; the reply is in Next Prompt"
             id))
   ((and (buffer-live-p buf)
         (with-current-buffer buf
           (and templedb-agent--process
                (process-live-p templedb-agent--process)
                (equal templedb-agent--session-id id))))
    (with-current-buffer buf
      (templedb-agent--fill-next-prompt text)
      (templedb-agent-send))
    (message "Sent to session #%s" id))
   (t
    (when (buffer-live-p buf)
      (with-current-buffer buf (templedb-agent--fill-next-prompt text)))
    (run-at-time 0.25 nil #'templedb-agent--roster-send-when-ready
                 buf id text (1+ attempts)))))

(defun templedb-agent-roster-answer ()
  "Answer a pending question for the session on the current line.

Asks round-trip through `agent_pending_asks', and the MCP handler polls
that table for its own row — so the answer only has to land in the DB,
not travel back through the session's own serve process. That is why a
question can be answered from here at all.

Only asks still inside the handler's poll deadline are offered: past it
nothing is listening and an answer would be written into the void."
  (interactive)
  (let* ((id (templedb-agent--roster-require-session))
         (asks (templedb-agent--roster-live-asks id)))
    (unless asks
      (user-error
       "No live question for #%s — expired asks need a reply in the session"
       id))
    (let* ((ask (if (= (length asks) 1)
                    (car asks)
                  (templedb-agent--roster-pick-ask asks)))
           (questions (append (alist-get 'questions (alist-get 'payload ask)) nil))
           (q (if (= (length questions) 1)
                  (car questions)
                (templedb-agent--roster-pick-question questions)))
           (text (or (alist-get 'question q) "answer"))
           ;; Keep the option alists intact rather than flattening to
           ;; labels here: the shared reader needs the descriptions to
           ;; annotate with, and it is what enforces require-match.
           (options (append (alist-get 'options q) nil))
           (answer (templedb-agent--ask-read-choice
                    (templedb-agent--ask-prompt text)
                    options
                    (alist-get 'multiSelect q))))
      ;; completing-read-multiple yields a list; the CLI takes one string.
      (when (listp answer)
        (setq answer (mapconcat #'identity answer ", ")))
      (when (string-empty-p (string-trim answer))
        (user-error "Empty answer"))
      (with-temp-buffer
        (let ((code (call-process templedb-agent-executable nil t nil
                                  "ai" "agent" "ask" "respond"
                                  (alist-get 'ask_id ask)
                                  "--question" text
                                  "--answer" answer)))
          (if (zerop code)
              (message "Answered #%s: %s" id answer)
            (user-error "%s" (string-trim (buffer-string))))))
      (templedb-agent-roster-refresh))))

(defun templedb-agent--roster-live-asks (id)
  "Pending, still-deliverable asks for session ID as a list of alists."
  (with-temp-buffer
    (let ((code (call-process templedb-agent-executable nil t nil
                              "--json" "ai" "agent" "ask" "list"
                              "--session" (number-to-string id)
                              "--questions-only" "--live")))
      (when (zerop code)
        (condition-case nil
            (append (json-read-from-string (buffer-string)) nil)
          (error nil))))))

(defun templedb-agent--roster-pick-ask (asks)
  "Prompt for one of ASKS."
  (let* ((choices (mapcar
                   (lambda (a)
                     (cons (format "%s · %s"
                                   (substring (alist-get 'ask_id a) 0 8)
                                   (or (alist-get 'question
                                                  (car (append (alist-get 'questions
                                                                          (alist-get 'payload a))
                                                               nil)))
                                       "(no text)"))
                           a))
                   asks))
         (pick (completing-read "Which question? " choices nil t)))
    (cdr (assoc pick choices))))

(defun templedb-agent--roster-pick-question (questions)
  "Prompt for one of QUESTIONS."
  (let* ((choices (mapcar (lambda (q)
                            (cons (or (alist-get 'question q) "(no text)") q))
                          questions))
         (pick (completing-read "Which question? " choices nil t)))
    (cdr (assoc pick choices))))

(defcustom templedb-agent-dispatch-isolation t
  "Whether roster dispatch provisions a session and edit workspace.

With this on, `templedb-agent-roster-dispatch' opens a `vcs_sessions'
row, exports it, and only then runs `templedb edit' — the documented
order, because the function that stamps the `checkouts' row deliberately
never creates a session, so an `edit' that runs first yields an unowned
tree that `checkout-gc' cannot clean.

Off, a dispatched agent shares whatever edit tree is newest for the
project, which is fine for one agent and a collision for two."
  :type 'boolean
  :group 'templedb-agent)

(defun templedb-agent--provision-isolation (project)
  "Open a vcs session and edit workspace for an agent on PROJECT.

Returns a cons of (SESSION-ID . WORKSPACE-PATH), or nil if either step
fails.  Callers that requested isolation must fail closed rather than
silently sharing an edit tree: the dangerous case is precisely when a
second agent appears after an earlier unisolated dispatch.

Order matters and is not interchangeable: the session must exist and be
exported *before* `templedb edit', or the workspace is created with
`session_id IS NULL' and nothing can later claim it."
  (let* ((name (format "agent-%s-%s" project
                       (format-time-string "%m%d-%H%M%S")))
         (session-id
          (with-temp-buffer
            (when (zerop (call-process templedb-agent-executable nil t nil
                                       "vcs" "session" "start" "--name" name))
              (goto-char (point-min))
              (when (re-search-forward "TEMPLEDB_SESSION_ID=\\([0-9]+\\)" nil t)
                (string-to-number (match-string 1)))))))
    (when session-id
      (let* ((process-environment
              (cons (format "TEMPLEDB_SESSION_ID=%d" session-id)
                    process-environment))
             (workspace
              (with-temp-buffer
                (when (zerop (call-process templedb-agent-executable nil t nil
                                           "edit" project))
                  (goto-char (point-min))
                  (when (re-search-forward "^\\s-*Workspace:\\s-*\\(.+\\)$" nil t)
                    (string-trim (match-string 1)))))))
        (if (and workspace (file-directory-p workspace))
            (cons session-id workspace)
          ;; Do not leave a session row behind for a workspace that never
          ;; appeared; an unused session is just another thing to reap.
          (call-process templedb-agent-executable nil nil nil
                        "vcs" "session" "end" (number-to-string session-id))
          nil)))))

(defun templedb-agent-roster-dispatch (project text &optional no-isolation)
  "Start a fresh session on PROJECT and send TEXT to it.
The roster equivalent of dispatching work: pick a target, state the
task, and let it land in WORKING without typing in a buffer.

Unless NO-ISOLATION (interactively, a prefix argument) the agent gets
its own vcs session and edit workspace, and stands in that workspace
rather than the project's repo path.  Isolation is fail-closed: if the
workspace cannot be provisioned, dispatch aborts instead of silently
sharing another agent's tree. See `templedb-agent-dispatch-isolation'."
  (interactive
   (list (completing-read "Dispatch on project: "
                          (templedb-agent--project-slugs) nil nil)
         (read-string "Task: ")
         current-prefix-arg))
  (when (string-empty-p (string-trim text))
    (user-error "Nothing to dispatch"))
  (let* ((want-isolation (and templedb-agent-dispatch-isolation
                              (not no-isolation)))
         (isolation (and want-isolation
                         (progn
                           (message "Provisioning session for %s…" project)
                           (templedb-agent--provision-isolation project)))))
    (when (and want-isolation (null isolation))
      (user-error
       "Could not provision an isolated workspace for %s; dispatch aborted (use C-u d to explicitly share)"
       project))
    ;; Dispatch must always mean NEW work.  Passing the provider explicitly
    ;; bypasses `templedb-agent-new''s resume offer, which otherwise can
    ;; inject a fleet task into an unrelated recent conversation.
    ;; Isolation goes in with it: restarting the process afterwards to add
    ;; the env var threw away the `session.create' already sent to it.
    (let ((templedb-agent--isolation isolation))
      (templedb-agent-new project templedb-agent-default-provider nil))
    (templedb-agent--roster-dispatch-when-ready (current-buffer) text 0)
    (if isolation
        (message "Dispatching on %s — session #%d in %s"
                 project (car isolation)
                 (abbreviate-file-name (cdr isolation)))
      (message "Dispatching on %s (explicitly unisolated)" project))))

(defun templedb-agent--roster-dispatch-when-ready (buf text attempts)
  "Wait for BUF's new session to exist, then send TEXT.
`templedb-agent-new' creates the session asynchronously, so there is a
window where the buffer exists but has no session id yet."
  (cond
   ((> attempts 60)
    (message "Session did not start in time; the task is in Next Prompt"))
   ((and (buffer-live-p buf)
         (with-current-buffer buf
           (and templedb-agent--session-id
                templedb-agent--process
                (process-live-p templedb-agent--process))))
    (with-current-buffer buf
      (templedb-agent--fill-next-prompt text)
      (templedb-agent-send))
    (templedb-agent-roster-refresh))
   (t
    (when (buffer-live-p buf)
      (with-current-buffer buf (templedb-agent--fill-next-prompt text)))
    (run-at-time 0.25 nil #'templedb-agent--roster-dispatch-when-ready
                 buf text (1+ attempts)))))

(defun templedb-agent--handoff-text (task source mode selection)
  "Build a durable-agent prompt from TASK and an Emacs SELECTION."
  (format "%s\n\nEmacs handoff\nsource: %s\nmode: %s\n\n--- selected context ---\n%s\n--- end selected context ---"
          task source mode selection))

;;;###autoload
(defun templedb-agent-promote-region (project task &optional no-isolation)
  "Promote the active region into a durable Temple Agent task on PROJECT.
This is intentionally generic: it works from source, Org, compilation,
or a gptel chat buffer without taking a dependency on any of them.

TASK says what the new agent should do.  The selected text becomes
explicit handoff context.  With a prefix argument, dispatch without an
isolated workspace."
  (interactive
   (progn
     (unless (use-region-p)
       (user-error "Select a region to promote first"))
     (list (completing-read "Project: "
                            (templedb-agent--project-slugs) nil nil)
           (read-string "Task for durable agent: ")
           current-prefix-arg)))
  (unless (use-region-p)
    (user-error "Select a region to promote first"))
  (let* ((source (or buffer-file-name (buffer-name)))
         (mode-name (symbol-name major-mode))
         (selection (buffer-substring-no-properties
                     (region-beginning) (region-end)))
         (prompt (templedb-agent--handoff-text
                  task source mode-name selection)))
    (templedb-agent-roster-dispatch project prompt no-isolation)))

(defun templedb-agent--roster-resume-when-ready (buf id attempts)
  "Resume session ID once BUF has actually opened it.
Poll for readiness instead of sleeping a fixed amount: provider startup
and DB recovery can both take longer than an arbitrary timer."
  (cond
   ((> attempts 40)
    (message "Session #%s did not become ready to resume" id))
   ((and (buffer-live-p buf)
         (with-current-buffer buf
           (and templedb-agent--process
                (process-live-p templedb-agent--process)
                (equal templedb-agent--session-id id))))
    (with-current-buffer buf (templedb-agent-resume)))
   (t
    (run-at-time 0.25 nil #'templedb-agent--roster-resume-when-ready
                 buf id (1+ attempts)))))

(defun templedb-agent-roster-resume ()
  "Resume the interrupted session on the current line."
  (interactive)
  (let* ((id (templedb-agent--roster-require-session))
         (existing (templedb-agent--roster-session-buffer id)))
    (if existing
        (with-current-buffer existing (templedb-agent-resume))
      (templedb-agent-open id)
      (templedb-agent--roster-resume-when-ready (current-buffer) id 0))))

(defun templedb-agent-roster-kill ()
  "Kill the session on the current line.
If an Emacs buffer for the session is live, close it cleanly (RPC
session.close + delete process + kill buffer). Otherwise mark the DB
row status='interrupted' so it stops showing as active."
  (interactive)
  (let ((id (templedb-agent--roster-require-session)))
    (when (y-or-n-p (format "Kill agent session #%s? " id))
      (let ((buf (or (templedb-agent--roster-session-buffer id)
                     (templedb-agent--session-buffer id))))
        (if (buffer-live-p buf)
            (with-current-buffer buf (templedb-agent-close))
          (templedb-agent--sql-execute
           (format "UPDATE agent_sessions SET status='interrupted', updated_at=datetime('now') WHERE id=%s" id))
          (message "Session #%s marked interrupted (no live buffer)" id)))
      (templedb-agent-roster-refresh))))

(defun templedb-agent-roster-reap ()
  "Reap orphaned `ai agent serve' subprocesses via `templedb ai agent stop-stale'.
Never kills by PID from here: `stop-stale' excludes its own ancestor
chain, which hand-rolled reaping has gotten wrong before."
  (interactive)
  (let ((output (with-temp-buffer
                  (call-process templedb-agent-executable nil t nil
                                "ai" "agent" "stop-stale")
                  (buffer-string))))
    (message "%s" (string-trim output)))
  (templedb-agent-roster-refresh))

(defun templedb-agent-roster-expire-asks ()
  "Mark asks past the handler's poll deadline as expired.
They are already undeliverable; this stops them being counted as
outstanding work forever."
  (interactive)
  (let ((output (with-temp-buffer
                  (call-process templedb-agent-executable nil t nil
                                "ai" "agent" "ask" "expire")
                  (buffer-string))))
    (message "%s" (string-trim output)))
  (templedb-agent-roster-refresh))

;;; Fleet management: the documented toolset

;; One list, two readers: the guide window renders it for the human and
;; the overseer brief hands it to the agent.  They cannot drift into two
;; different accounts of how to manage a fleet, which is the whole point
;; of not writing the agent's prompt by hand somewhere else.
;;
;; Every entry is a *read* unless marked DANGER.  The roster's own keys
;; cover the destructive actions with a confirm prompt in front of them;
;; an agent reaching for the CLI equivalent has no such prompt, which is
;; why the brief below tells it to ask first.
(defconst templedb-agent--fleet-tools
  '(("templedb --json ai agent fleet"
     "The roster itself: every session bucketed, with `reason', a
stall flag and F/T/Q counts. This buffer renders exactly this call,
so it is the shared vocabulary — quote bucket and reason verbatim.")
    ("templedb ai agent fleet --bucket needs_input"
     "Just the sessions blocked on a human. Start here.")
    ("templedb ai agent sessions --project SLUG --status running"
     "Flat session list. --status running/waiting/interrupted/created/
closed, --provider, --min-msgs N, --recent-days N, --limit N.")
    ("templedb ai agent ask list --live"
     "The questions agents are blocked on. --live keeps it to asks
still inside the handler's 600s poll deadline — the only ones an
answer can still reach. --session N to scope it.")
    ("templedb ai agent log --project SLUG --limit N"
     "Recent agent work log — what the fleet has actually been doing.")
    ("templedb ai agent doctor --provider claude-code"
     "Provider health. Run this before blaming a stalled session on
the agent: a dead provider looks identical from the roster.")
    ("templedb ai agent notify list --unsent"
     "Queued email check-ins; `notify show N' for one row.")
    ("templedb ai agent ask respond ID --answer TEXT"
     "DANGER — answers a live question *as the user*. The ask row is
the delivery mechanism: a real human is waiting at that prompt and
your text is what they get. Never use it to test anything. Ask the
user before answering on their behalf.")
    ("templedb ai agent ask expire --dry-run"
     "DANGER without --dry-run — writes off every ask past its
deadline. They are already undeliverable, but this is not reversible.")
    ("templedb ai agent stop-stale --dry-run"
     "DANGER without --dry-run — stops stray `ai agent serve'
processes. ALWAYS use this instead of kill/pkill on a serve PID: it
auto-excludes its own ancestor chain, and a hand-rolled kill can take
out the server hosting the session that issued it."))
  "Commands for inspecting and managing the agent fleet.
Each entry is (COMMAND DESCRIPTION). A description beginning with
DANGER marks an action with no undo; see `templedb-agent--fleet-brief'.")

(defun templedb-agent--fleet-tools-text (&optional indent)
  "Render `templedb-agent--fleet-tools' as plain text, INDENT spaces in."
  (let ((pad (make-string (or indent 0) ?\s)))
    (mapconcat
     (lambda (tool)
       (concat pad (car tool) "\n"
               (mapconcat (lambda (l) (concat pad "    " l))
                          (split-string (cadr tool) "\n" t) "\n")))
     templedb-agent--fleet-tools "\n\n")))

;;; The guide window

(defun templedb-agent--roster-key-lines ()
  "Key/action lines for the guide, resolved against the live keymaps.
Must run in the roster buffer: `substitute-command-keys' reads the
*active* maps, which is what makes this report the evil aliases to an
evil user and the plain bindings to everyone else."
  (mapcar
   (lambda (pair)
     (cons (substitute-command-keys (format "\\[%s]" (car pair)))
           (cdr pair)))
   '((templedb-agent-roster-open        . "open the session in its own buffer — a full chat with that agent")
     (templedb-agent-roster-reply       . "send one line to it without leaving the roster (queued as guidance if it is working)")
     (templedb-agent-roster-answer      . "answer a live question inline")
     (templedb-agent-roster-chat        . "chat with the fleet overseer about everything that is running")
     (templedb-agent-roster-dispatch    . "start a fresh agent on a task (C-u first = explicitly no isolated workspace)")
     (templedb-agent-roster-next-attention . "jump to the next session that needs a human")
     (templedb-agent-roster-resume      . "resume an interrupted run")
     (templedb-agent-roster-kill        . "kill this session's run")
     (templedb-agent-roster-reap        . "reap orphaned `ai agent serve' processes")
     (templedb-agent-roster-expire-asks . "write off asks past their deadline")
     (templedb-agent-roster-next        . "next row")
     (templedb-agent-roster-previous    . "previous row")
     (templedb-agent-roster-filter-project . "filter by project")
     (templedb-agent-roster-filter      . "filter by substring")
     (templedb-agent-roster-toggle-bucket . "fold the bucket at point")
     (templedb-agent-roster-refresh     . "refresh now")
     (templedb-agent-roster-toggle-auto-refresh . "toggle auto-refresh")
     (templedb-agent-roster-guide       . "this guide")
     (quit-window                       . "quit"))))

(defun templedb-agent-roster-guide ()
  "Show what every roster key does, and how to manage the fleet.
The key column is read out of the keymaps that are live *here*, so it
shows the bindings this config actually has rather than the ones the
source happens to list."
  (interactive)
  (let ((keys (templedb-agent--roster-key-lines))
        (evil (bound-and-true-p evil-local-mode)))
    (with-help-window "*Temple Agent Roster Guide*"
      (with-current-buffer standard-output
        (insert "Temple Agent Roster\n")
        (insert "===================\n\n")
        (insert "Every agent session you have, bucketed by who is blocked on whom.\n"
                "The buckets come from `templedb ai agent fleet --json', so this\n"
                "buffer, the CLI and the GUI cannot drift into three definitions.\n\n")
        (insert "Keys\n----\n")
        (when evil
          (insert "(evil is on, so these are the motion-state aliases; the plain\n"
                  "bindings k K n / g G are left to vim and still move the cursor.)\n"))
        (dolist (k keys)
          (insert (format "  %-8s %s\n" (car k) (cdr k))))
        (insert "\nBuckets\n-------\n")
        (dolist (spec templedb-agent--roster-buckets)
          (insert (format "  %-16s %s\n" (nth 1 spec)
                          (pcase (nth 0 spec)
                            ("needs_input" "a live ask or an undecided decision — it is stopped, waiting on you")
                            ("working"     "running; `⚠ stalled' when the newest event is over 180s old")
                            ("attention"   "failed, cancelled or interrupted — interrupted is resumable, so not done")
                            ("done"        "finished its turn; your move")
                            ("idle"        "finished over 2d ago, or never started")
                            (_ "")))))
        (insert "\n  Badges on a row: F findings · T open todos · Q unanswered questions\n")
        (insert "\nManaging the fleet from a shell\n")
        (insert "-------------------------------\n")
        (insert "The same toolset the overseer gets:\n\n")
        (insert (templedb-agent--fleet-tools-text 2))
        (insert "\n")))))

;;; The overseer chat

(defcustom templedb-agent-roster-overseer-project "templedb"
  "Project slug the fleet overseer session runs on.
The fleet lives in TempleDB's own database, so the overseer wants the
project whose CLI it will be calling, not the project being worked on."
  :type 'string
  :group 'templedb-agent)

(defconst templedb-agent--overseer-buffer "*Temple Agent: Fleet*")

(defun templedb-agent--fleet-digest ()
  "A compact text snapshot of the fleet, for the overseer's first prompt.
Seeded rather than left to a tool call so the agent's first answer is
about the fleet you are looking at, not an empty context."
  (let* ((payload (templedb-agent--roster-fetch))
         (rows (append (alist-get 'rows payload) nil)))
    (if (null rows)
        "The roster is currently empty."
      (mapconcat
       (lambda (r)
         ;; `json-read-from-string' gives t / :json-false, so test with
         ;; `eq ... t' exactly as `templedb-agent--roster-row-line' does;
         ;; :json-false is non-nil and would mark every row stalled.
         (format "  #%-4s %-12s %-11s %-9s %s%s — %s"
                 (alist-get 'id r)
                 (or (alist-get 'project_slug r) "-")
                 (or (alist-get 'bucket r) "?")
                 (or (alist-get 'age_label r) "")
                 (truncate-string-to-width
                  (replace-regexp-in-string
                   "[\n\t]+" " " (or (alist-get 'title r) "(untitled)"))
                  52 nil nil "…")
                 (if (eq (alist-get 'stalled r) t) "  [STALLED]" "")
                 (or (alist-get 'reason r) "")))
       rows "\n"))))

(defun templedb-agent--fleet-brief ()
  "The overseer's opening prompt: its job, the fleet, and its tools."
  (concat
   "You are the fleet overseer for this TempleDB agent roster. I am\n"
   "looking at the roster in Emacs and want to talk about what is\n"
   "running — what is stuck and why, what is worth killing, what is\n"
   "waiting on me, what to dispatch next.\n\n"
   "Answer about the fleet, not about code. Keep it short: I am\n"
   "triaging, not reading a report. Quote bucket names and `reason'\n"
   "verbatim so we are describing the same rows.\n\n"
   "Snapshot at the moment this session opened — re-read it with the\n"
   "fleet command below rather than trusting it later in the\n"
   "conversation, because it goes stale within seconds:\n\n"
   (templedb-agent--fleet-digest) "\n\n"
   "Your toolset. Read freely. Anything marked DANGER has no undo and\n"
   "acts on sessions a human is using, so propose it and wait for me to\n"
   "say yes — do not run it to find out what it does:\n\n"
   (templedb-agent--fleet-tools-text 2) "\n\n"
   "Start by telling me what actually needs me right now."))

(defun templedb-agent-roster-chat (&optional restart)
  "Chat with a fleet overseer about the sessions on this roster.
Opens a session seeded with the current fleet snapshot and the
documented management toolset, in a side window so the roster stays
visible. With RESTART (a prefix argument) start a fresh overseer
instead of returning to the running one.

The overseer is dispatched *without* an isolated workspace: it reads
the fleet and advises, so provisioning a vcs session and an edit tree
for it would leave an unowned checkout behind for nothing."
  (interactive "P")
  (let ((existing (get-buffer templedb-agent--overseer-buffer)))
    (if (and existing (not restart)
             (buffer-live-p existing)
             (with-current-buffer existing templedb-agent--session-id))
        (progn (templedb-agent--roster-display-side existing)
               (message "Overseer #%s — `g r' in the roster for a fresh snapshot"
                        (with-current-buffer existing
                          templedb-agent--session-id)))
      (when (and existing (buffer-live-p existing))
        (kill-buffer existing))
      (let* ((brief (templedb-agent--fleet-brief))
             (project templedb-agent-roster-overseer-project)
             (buf (templedb-agent--overseer-start project)))
        (templedb-agent--roster-dispatch-when-ready buf brief 0)
        (templedb-agent--roster-display-side buf)
        (message "Fleet overseer starting on %s…" project)))))

(defun templedb-agent--overseer-start (project)
  "Create the overseer buffer on PROJECT with a fresh session, return it.
Deliberately not `templedb-agent-new': that offers to resume the
project's most recent live session, and the overseer must never land in
one.  The candidate it offers can be any running session on PROJECT, so
accepting would inject this brief into somebody else's conversation
mid-run — and the offer arrives from a process filter, where a modal
prompt is already a bad place to be.  Straight to session.create."
  (let ((buf (get-buffer-create templedb-agent--overseer-buffer)))
    (with-current-buffer buf
      (templedb-agent-mode)
      ;; `templedb-agent-roster-chat' finds this buffer by exact name, so
      ;; it is the one session buffer that must not be renamed for its
      ;; project and title.
      (setq templedb-agent--buffer-name-pinned t)
      (setq templedb-agent--project project)
      (setq templedb-agent--projects (list project))
      (setq templedb-agent--context-config nil)
      (templedb-agent--ensure-context-config project)
      (setq templedb-agent--provider templedb-agent-default-provider)
      (setq templedb-agent--session-id nil)
      (templedb-agent--render-buffer)
      (templedb-agent--set-now "Starting fleet overseer…")
      (templedb-agent--start-process)
      (templedb-agent--overseer-wait-then-create buf 0))
    ;; A fleet view, not a session on its project: it talks about the
    ;; roster. Pinned above, so `--retitle-buffer' never files it into the
    ;; overseer project's layout; under `fleet' scope it joins the agents
    ;; layout with the roster it serves.
    (templedb-agent--perspective-fleet-view buf)
    buf))

(defun templedb-agent--overseer-wait-then-create (buf attempts)
  "Poll for BUF's process, then create its session. Give up after ~10s."
  (cond
   ((> attempts 50)
    (when (buffer-live-p buf)
      (with-current-buffer buf
        (templedb-agent--set-now "Failed to start agent process"))))
   ((and (buffer-live-p buf)
         (with-current-buffer buf
           (and templedb-agent--process
                (process-live-p templedb-agent--process))))
    (with-current-buffer buf
      (templedb-agent--do-create-session buf)))
   (t
    (run-at-time 0.2 nil #'templedb-agent--overseer-wait-then-create
                 buf (1+ attempts)))))

(defun templedb-agent--roster-display-side (buf)
  "Show BUF beside the roster without stealing the roster's window."
  (display-buffer
   buf '((display-buffer-reuse-window display-buffer-in-side-window)
         (side . right) (slot . 0) (window-width . 0.45))))

(defun templedb-agent--sql-execute (sql)
  "Execute SQL against the TempleDB SQLite database (write mode)."
  (let* ((db-path (or (and (boundp 'templedb-db-path) templedb-db-path)
                      (expand-file-name "~/.local/share/templedb/templedb.sqlite")))
         (sqlite3 (or (executable-find "sqlite3")
                      (car (file-expand-wildcards "/nix/store/*-sqlite-*-bin/bin/sqlite3"))
                      "sqlite3")))
    (call-process sqlite3 nil nil nil db-path sql)))

;;;; Manager — the 1000-foot view, one line per project
;;
;; The roster answers "what is this session doing". At 25 projects and
;; 300+ sessions nothing answered "which project needs me", so the only
;; way to find that out was to read every row. This buffer sits one
;; altitude above it: a line per project, urgent first, RET to descend
;; into the roster already filtered to that project.
;;
;; It renders `templedb ai agent fleet --rollup --json', the same
;; aggregation `templedb summary' prints, so the two cannot drift.

(defvar templedb-agent--manager-buffer "*templedb-manager*"
  "Name of the manager buffer.")

(defvar-local templedb-agent--manager-projects nil
  "Parsed `projects' list from the last `fleet --rollup' fetch.")

(defvar templedb-agent-manager-mode-map
  (let ((map (make-sparse-keymap)))
    (set-keymap-parent map special-mode-map)
    (define-key map (kbd "RET") #'templedb-agent-manager-open)
    (define-key map (kbd "n")   #'next-line)
    (define-key map (kbd "p")   #'previous-line)
    (define-key map (kbd "g")   #'templedb-agent-manager-refresh)
    (define-key map (kbd "R")   #'templedb-agent-roster)
    (define-key map (kbd "?")   #'templedb-agent-manager-guide)
    map)
  "Keymap for `templedb-agent-manager-mode'.")

(define-derived-mode templedb-agent-manager-mode special-mode "TAgent-Manager"
  "Per-project rollup of the agent fleet."
  (setq truncate-lines t))

(defun templedb-agent--manager-fetch ()
  "Return the `projects' list from `fleet --rollup --json', or nil."
  (let ((args (append (list "--json" "ai" "agent" "fleet" "--rollup")
                      (when templedb-agent-roster-recent-days
                        (list "--recent-days"
                              (number-to-string
                               templedb-agent-roster-recent-days)))
                      (when templedb-agent-roster-idle-days
                        (list "--idle-days"
                              (number-to-string
                               templedb-agent-roster-idle-days))))))
    (with-temp-buffer
      (when (zerop (apply #'call-process templedb-agent-executable
                          nil t nil args))
        (condition-case nil
            (alist-get 'projects
                       (let ((json-object-type 'alist)
                             (json-array-type 'list))
                         (goto-char (point-min))
                         (json-read)))
          (error nil))))))

(defun templedb-agent--manager-age (secs)
  "Humanise SECS for the oldest-wait column."
  (cond ((null secs) "-")
        ((< secs 3600) (format "%dm" (/ secs 60)))
        ((< secs 86400) (format "%dh" (/ secs 3600)))
        (t (format "%dd" (/ secs 86400)))))

(defun templedb-agent--manager-insert (p)
  "Insert one project line for rollup entry P."
  (let* ((slug (or (alist-get 'slug p) "?"))
         (needs (or (alist-get 'needs_you p) 0))
         (working (or (alist-get 'working p) 0))
         (stalled (or (alist-get 'stalled p) 0))
         (attention (or (alist-get 'attention p) 0))
         (idle (or (alist-get 'idle p) 0))
         (resumable (or (alist-get 'resumable p) 0))
         (todos (or (alist-get 'todos_open p) 0))
         (expired (or (alist-get 'expired_asks p) 0))
         (oldest (alist-get 'oldest_wait p))
         (start (point))
         ;; The face is the headline: what this project wants from you.
         (face (cond ((> needs 0) 'templedb-agent-roster-needs-input-face)
                     ((> stalled 0) 'templedb-agent-roster-attention-face)
                     ((> attention 0) 'templedb-agent-roster-attention-face)
                     ((> working 0) 'templedb-agent-roster-working-face)
                     (t 'templedb-agent-roster-idle-face)))
         (bits (delq nil
                     (list
                      (when (> needs 0) (format "%d needs you" needs))
                      (when (> stalled 0) (format "%d stalled" stalled))
                      (when (> attention 0) (format "%d attention" attention))
                      (when (> working 0) (format "%d working" working))
                      (when (> resumable 0) (format "%d resumable" resumable))
                      (when (and (zerop needs) (zerop stalled)
                                 (zerop attention) (zerop working))
                        (format "%d idle" idle))))))
    (insert (propertize (format "  %-22s" (truncate-string-to-width slug 22))
                        'face face)
            (propertize (mapconcat #'identity bits ", ") 'face face))
    (when oldest
      (insert (propertize (format "   oldest %s"
                                  (templedb-agent--manager-age oldest))
                          'face 'templedb-agent-roster-idle-face)))
    (insert "\n")
    (when (or (> todos 0) (> expired 0))
      (insert (propertize
               (format "  %-22s %s\n" ""
                       (mapconcat
                        #'identity
                        (delq nil
                              (list (when (> todos 0)
                                      (format "%d open todo(s)" todos))
                                    (when (> expired 0)
                                      (format "%d ask(s) expired unanswered"
                                              expired))))
                        " · "))
               'face 'templedb-agent-roster-idle-face)))
    ;; Identity for RET, on every line of the entry so point anywhere works.
    (put-text-property start (point) 'templedb-manager-project slug)))

(defun templedb-agent-manager-refresh ()
  "Re-fetch and redraw the manager buffer."
  (interactive)
  (let ((was (templedb-agent--manager-project-at-point))
        (projects (templedb-agent--manager-fetch))
        (inhibit-read-only t))
    (setq templedb-agent--manager-projects projects)
    (erase-buffer)
    (if (null projects)
        (insert "  `templedb --json ai agent fleet --rollup' failed —\n"
                "  check that the installed templedb has the `--rollup'\n"
                "  flag (templedb ai agent fleet --help).\n")
      (let ((waiting (apply #'+ (mapcar (lambda (p)
                                          (or (alist-get 'needs_you p) 0))
                                        projects)))
            (stalled (apply #'+ (mapcar (lambda (p)
                                          (or (alist-get 'stalled p) 0))
                                        projects))))
        (insert (propertize
                 (format "  %s%s  —  %d project(s)\n\n"
                         (if (> waiting 0)
                             (format "%d session(s) waiting on you" waiting)
                           "nothing waiting on you")
                         (if (> stalled 0)
                             (format ", %d stalled" stalled) "")
                         (length projects))
                 'face (if (> waiting 0)
                           'templedb-agent-roster-needs-input-face
                         'templedb-agent-roster-idle-face)))
        (dolist (p projects) (templedb-agent--manager-insert p))
        (insert (propertize
                 "\n  RET project roster   R full roster   g refresh   ? help\n"
                 'face 'templedb-agent-roster-idle-face))))
    (goto-char (point-min))
    (when (and was (text-property-search-forward
                    'templedb-manager-project was #'equal))
      (beginning-of-line))))

(defun templedb-agent--manager-project-at-point ()
  "Project slug on the current line, or nil."
  (get-text-property (line-beginning-position) 'templedb-manager-project))

(defun templedb-agent-manager-open ()
  "Open the roster filtered to the project on the current line."
  (interactive)
  (let ((slug (templedb-agent--manager-project-at-point)))
    (unless slug
      (user-error "No project on this line"))
    (templedb-agent-roster)
    ;; `templedb-agent-roster' has selected the roster buffer, so the
    ;; buffer-local filter below lands in the right place.
    (setq templedb-agent--roster-project
          (unless (string= slug "(no project)") slug))
    (templedb-agent-roster-refresh)))

(defun templedb-agent-manager-guide ()
  "Explain the manager buffer."
  (interactive)
  (message "%s" (concat
                 "Manager: one line per project, most urgent first. "
                 "RET descends into that project's roster. "
                 "Colour = what the project wants: "
                 "needs-you / stalled / working / idle. "
                 "Counts come from `ai agent fleet --rollup'.")))

;;;###autoload
(defun templedb-agent-manager ()
  "Show the per-project fleet rollup — which project needs you."
  (interactive)
  (let ((buf (get-buffer-create templedb-agent--manager-buffer)))
    (with-current-buffer buf
      (unless (derived-mode-p 'templedb-agent-manager-mode)
        (templedb-agent-manager-mode))
      (templedb-agent-manager-refresh))
    (templedb-agent--perspective-fleet-view buf)
    (pop-to-buffer buf)))

;;;###autoload
(defun templedb-agent-roster ()
  "Show the Temple Agent roster: every session bucketed by who is blocked."
  (interactive)
  (let ((buf (get-buffer-create templedb-agent--roster-buffer)))
    (with-current-buffer buf
      (unless (derived-mode-p 'templedb-agent-roster-mode)
        (templedb-agent-roster-mode))
      (templedb-agent--roster-start-timer)
      (templedb-agent-roster-refresh))
    (templedb-agent--perspective-fleet-view buf)
    (pop-to-buffer buf)))

;;;###autoload
(defalias 'templedb-agent-list #'templedb-agent-roster
  "List Temple Agent sessions. Now the bucketed roster.")

;;;###autoload
(defun templedb-agent-doctor ()
  "Check Temple Agent provider health."
  (interactive)
  (message "%s" (string-trim
                 (with-temp-buffer
                   (call-process templedb-agent-executable nil t nil
                                 "ai" "agent" "doctor"
                                 "--provider" templedb-agent-default-provider)
                   (buffer-string)))))

;;;###autoload
(defun templedb-agent-fork ()
  "Fork the current agent session."
  (interactive)
  (unless templedb-agent--session-id
    (user-error "No active session to fork"))
  (templedb-agent--send
   "session.fork"
   `((session_id . ,templedb-agent--session-id))
   (lambda (result)
     (templedb-agent-open (alist-get 'id result)))))

;;;###autoload
(defun templedb-agent-switch ()
  "Switch to a different agent session."
  (interactive)
  (let* ((output (with-temp-buffer
                   (call-process templedb-agent-executable nil t nil
                                 "--json" "ai" "agent" "sessions")
                   (buffer-string)))
         (sessions (condition-case nil (json-read-from-string output) (error nil))))
    (if (or (null sessions) (= (length sessions) 0))
        (message "No sessions to switch to")
      (let* ((choices (mapcar (lambda (s)
                                (format "%d: %s [%s]"
                                        (alist-get 'id s)
                                        (or (alist-get 'title s) "(untitled)")
                                        (alist-get 'status s)))
                              (append sessions nil)))
             (choice (completing-read "Session: " choices nil t))
             (id (string-to-number choice)))
        (templedb-agent-open id)))))

;;;; Context basket

(defvar templedb-agent--context-items
  '((project_prompt . "Project prompt (rules, workflow, MCP tools)")
    (recent_commits . "Recent commits")
    (file_tree      . "Full file tree")
    (schema         . "Language breakdown")
    (env            . "Environment")
    (selected_files . "Selected files (contents)"))
  "Available context item types and labels.")

(defvar templedb-agent--context-defaults
  '((project_prompt . t)
    (recent_commits . t)
    (file_tree      . nil)
    (schema         . nil)
    (env            . nil)
    (selected_files . nil))
  "Default toggle state for context items.")

(defun templedb-agent--ensure-context-config (slug)
  "Ensure SLUG has an entry in the context config."
  (unless (assoc slug templedb-agent--context-config)
    (push (cons slug (copy-alist templedb-agent--context-defaults))
          templedb-agent--context-config)))

(defun templedb-agent--query-project-stats (slug)
  "Query TempleDB for project stats. Returns plist with :files :lines :commits :envs :name.
Uses sqlite3 directly for speed (no process startup)."
  (or (cdr (assoc slug templedb-agent--project-stats))
      (condition-case nil
          (let* ((db-path (or (and (boundp 'templedb-db-path) templedb-db-path)
                              (expand-file-name "~/.local/share/templedb/templedb.sqlite")))
                 (sqlite3 (or (executable-find "sqlite3")
                              (car (file-expand-wildcards "/nix/store/*-sqlite-*-bin/bin/sqlite3"))
                              "sqlite3"))
                 (sql (format "SELECT
                    p.name,
                    (SELECT COUNT(*) FROM project_files WHERE project_id=p.id AND status='active') as files,
                    (SELECT COALESCE(SUM(lines_of_code),0) FROM project_files WHERE project_id=p.id) as lines,
                    (SELECT COUNT(*) FROM vcs_commits WHERE project_id=p.id) as commits,
                    (SELECT COUNT(*) FROM nix_environments WHERE project_id=p.id AND is_active=1) as envs,
                    (SELECT COUNT(*) FROM project_env_vars WHERE project_id=p.id) as vars
                  FROM projects p WHERE p.slug='%s'" slug))
                 (output (with-temp-buffer
                           (call-process sqlite3 nil t nil "-separator" "|" db-path sql)
                           (buffer-string)))
                 (parts (split-string (string-trim output) "|")))
            (when (>= (length parts) 6)
              (let ((stats (list :name (nth 0 parts)
                                 :files (string-to-number (nth 1 parts))
                                 :lines (string-to-number (nth 2 parts))
                                 :commits (string-to-number (nth 3 parts))
                                 :envs (string-to-number (nth 4 parts))
                                 :vars (string-to-number (nth 5 parts)))))
                (push (cons slug stats) templedb-agent--project-stats)
                stats)))
        (error nil))))

(defun templedb-agent--context-item-label (key stats)
  "Return an enriched label for context item KEY using STATS."
  (let ((files (or (plist-get stats :files) 0))
        (lines (or (plist-get stats :lines) 0))
        (commits (or (plist-get stats :commits) 0))
        (envs (or (plist-get stats :envs) 0))
        (vars (or (plist-get stats :vars) 0)))
    (pcase key
      ('project_prompt
       "Project prompt -- CLI paths, MCP tools, workflow rules")
      ('recent_commits
       (format "Recent commits -- last 5 of %d total" commits))
      ('file_tree
       (format "Full file tree -- %d files, %s lines"
               files (templedb-agent--format-number lines)))
      ('schema
       "Language breakdown -- files and lines per language")
      ('env
       (if (> (+ envs vars) 0)
           (format "Environment -- %d envs, %d vars" envs vars)
         "Environment -- none configured"))
      ('selected_files
       "Selected files -- include full source of chosen files")
      (_ (or (cdr (assq key templedb-agent--context-items)) (symbol-name key))))))

(defun templedb-agent--format-number (n)
  "Format number N with K/M suffix."
  (cond
   ((>= n 1000000) (format "%.1fM" (/ n 1000000.0)))
   ((>= n 1000) (format "%.1fK" (/ n 1000.0)))
   (t (number-to-string n))))

(defun templedb-agent--query-detail (sql)
  "Run a quick SQL query against TempleDB, return lines."
  (condition-case nil
      (let* ((db-path (or (and (boundp 'templedb-db-path) templedb-db-path)
                          (expand-file-name "~/.local/share/templedb/templedb.sqlite")))
             (sqlite3 (or (executable-find "sqlite3")
                          (car (file-expand-wildcards "/nix/store/*-sqlite-*-bin/bin/sqlite3"))
                          "sqlite3")))
        (with-temp-buffer
          (call-process sqlite3 nil t nil "-separator" "|" db-path sql)
          (string-trim (buffer-string))))
    (error "")))

(defun templedb-agent--insert-context-basket ()
  "Insert the context basket with per-project Org sub-trees and inline previews."
  (let ((projects (or templedb-agent--projects
                      (when templedb-agent--project
                        (list templedb-agent--project)))))
    (if (not projects)
        (insert "(no projects -- use , x a to add one)\n")
      (dolist (slug projects)
        (templedb-agent--ensure-context-config slug)
        (let* ((items (cdr (assoc slug templedb-agent--context-config)))
               (stats (templedb-agent--query-project-stats slug))
               (name (or (plist-get stats :name) slug))
               (files (or (plist-get stats :files) 0))
               (lines (or (plist-get stats :lines) 0))
               (commits (or (plist-get stats :commits) 0))
               (envs (or (plist-get stats :envs) 0))
               (vars (or (plist-get stats :vars) 0)))

          ;; Project heading with properties
          (insert (format "** %s\n" name))
          (insert ":PROPERTIES:\n")
          (insert (format ":SLUG: %s\n" slug))
          (insert (format ":FILES: %d\n" files))
          (insert (format ":LINES: %s\n" (templedb-agent--format-number lines)))
          (insert (format ":COMMITS: %d\n" commits))
          (insert ":END:\n\n")

          ;; Each context item as a sub-heading with preview
          ;; --- Project Prompt ---
          (let ((val (alist-get 'project_prompt items)))
            (insert (format "*** %s Project Prompt\n"
                            (if val "ACTIVE" "OFF")))
            (insert "CLI paths, MCP tools, workflow rules, vibe-style context.\n")
            (insert "Same prompt used by =templedb ai vibe start=.\n\n"))

          ;; --- Recent Commits ---
          (let ((val (alist-get 'recent_commits items)))
            (insert (format "*** %s Recent Commits (%d total)\n"
                            (if val "ACTIVE" "OFF") commits))
            (when (and val (> commits 0))
              (let ((output (templedb-agent--query-detail
                             (format "SELECT substr(commit_hash,1,8) || ' ' || substr(commit_message,1,60) || ' (' || commit_timestamp || ')'
                                      FROM vcs_commits WHERE project_id=(SELECT id FROM projects WHERE slug='%s')
                                      ORDER BY commit_timestamp DESC LIMIT 5" slug))))
                (when (not (string-empty-p output))
                  (dolist (line (split-string output "\n"))
                    (insert (format "- ~%s~\n" line)))))
              (insert "\n")))

          ;; --- File Tree ---
          (let ((val (alist-get 'file_tree items)))
            (insert (format "*** %s File Tree (%d files, %s lines)\n"
                            (if val "ACTIVE" "OFF")
                            files (templedb-agent--format-number lines)))
            (when val
              (let ((output (templedb-agent--query-detail
                             (format "SELECT DISTINCT
                                        CASE WHEN instr(file_path,'/')>0
                                             THEN substr(file_path,1,instr(file_path,'/')-1)
                                             ELSE file_path END as dir
                                      FROM project_files
                                      WHERE project_id=(SELECT id FROM projects WHERE slug='%s')
                                        AND status='active'
                                      ORDER BY dir LIMIT 20" slug))))
                (when (not (string-empty-p output))
                  (insert "Top-level:\n")
                  (dolist (dir (split-string output "\n"))
                    (insert (format "- =%s/=\n" dir)))
                  (insert "\n")))))

          ;; --- Language Breakdown ---
          (let ((val (alist-get 'schema items)))
            (insert (format "*** %s Language Breakdown\n"
                            (if val "ACTIVE" "OFF")))
            (when val
              (let ((output (templedb-agent--query-detail
                             (format "SELECT
                                CASE
                                  WHEN file_path LIKE '%%.py' THEN 'Python'
                                  WHEN file_path LIKE '%%.js' THEN 'JavaScript'
                                  WHEN file_path LIKE '%%.ts' OR file_path LIKE '%%.tsx' THEN 'TypeScript'
                                  WHEN file_path LIKE '%%.nix' THEN 'Nix'
                                  WHEN file_path LIKE '%%.el' THEN 'Emacs Lisp'
                                  WHEN file_path LIKE '%%.json' THEN 'JSON'
                                  WHEN file_path LIKE '%%.sql' THEN 'SQL'
                                  WHEN file_path LIKE '%%.css' THEN 'CSS'
                                  WHEN file_path LIKE '%%.html' THEN 'HTML'
                                  ELSE 'Other'
                                END || '|' || COUNT(*) || '|' || COALESCE(SUM(lines_of_code),0)
                              FROM project_files
                              WHERE project_id=(SELECT id FROM projects WHERE slug='%s') AND status='active'
                              GROUP BY 1 ORDER BY COUNT(*) DESC" slug))))
                (when (not (string-empty-p output))
                  (insert "| Language | Files | Lines |\n")
                  (insert "|----------+-------+-------|\n")
                  (dolist (line (split-string output "\n"))
                    (let ((cols (split-string line "|")))
                      (when (>= (length cols) 3)
                        (insert (format "| %s | %s | %s |\n"
                                        (nth 0 cols) (nth 1 cols) (nth 2 cols))))))
                  (insert "\n")))))

          ;; --- Environment ---
          (let ((val (alist-get 'env items)))
            (insert (format "*** %s Environment (%d envs, %d vars)\n"
                            (if val "ACTIVE" "OFF") envs vars))
            (when (and val (> (+ envs vars) 0))
              (when (> envs 0)
                (let ((output (templedb-agent--query-detail
                               (format "SELECT env_name || ': ' || COALESCE(description,'')
                                        FROM nix_environments
                                        WHERE project_id=(SELECT id FROM projects WHERE slug='%s') AND is_active=1" slug))))
                  (when (not (string-empty-p output))
                    (insert "Nix environments:\n")
                    (dolist (line (split-string output "\n"))
                      (insert (format "- %s\n" line))))))
              (when (> vars 0)
                (let ((output (templedb-agent--query-detail
                               (format "SELECT var_name || ': ' || COALESCE(description,'')
                                        FROM project_env_vars
                                        WHERE project_id=(SELECT id FROM projects WHERE slug='%s')
                                        ORDER BY var_name LIMIT 10" slug))))
                  (when (not (string-empty-p output))
                    (insert "Variables:\n")
                    (dolist (line (split-string output "\n"))
                      (insert (format "- =%s=\n" line))))))
              (insert "\n")))

          ;; --- Selected Files ---
          (let ((val (alist-get 'selected_files items)))
            (insert (format "*** %s Selected Files\n"
                            (if val "ACTIVE" "OFF")))
            (insert "Use =, x b= to add current buffer or =, x v= for selection.\n\n"))

          )))))

(defun templedb-agent--fold-context ()
  "Fold the Context section to a line per item.
The first project shows what is sent and what is not; any others show
their name. TAB opens a line."
  (when-let ((start (templedb-agent--find-section 'context)))
    (let ((end (copy-marker (templedb-agent--section-end 'context)))
          (first t))
      (save-excursion
        (goto-char start)
        (while (re-search-forward "^\\*\\(\\*\\|\\*\\*\\) " end t)
          (let ((project (= (length (match-string 1)) 1)))
            (save-excursion
              (beginning-of-line)
              (cond ((not project) (org-fold-hide-subtree))
                    (first (org-fold-hide-entry))
                    (t (org-fold-hide-subtree))))
            (when project
              (unless first (org-end-of-subtree t))
              (setq first nil)))))
      (set-marker end nil))))

(defun templedb-agent--render-context-section ()
  "Re-render just the Context section in place."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start 'context)))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (let ((inhibit-read-only t))
          (delete-region start end)
          (goto-char start)
          (templedb-agent--insert-context-basket)
          (insert "\n"))
        (templedb-agent--fold-context)))))

(defun templedb-agent--get-goal-text ()
  "Get the text from the Goal section."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start 'goal)))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (let ((text (string-trim (buffer-substring-no-properties start end))))
          ;; Filter out the placeholder text
          (if (string-match-p "^Set your goal here" text)
              nil
            (unless (string-empty-p text) text)))))))

(defun templedb-agent--set-goal (text)
  "Set the Goal section text."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start 'goal)))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (let ((inhibit-read-only t))
          (delete-region start end)
          (goto-char start)
          (insert text "\n\n"))))))

(defun templedb-agent--auto-goal-from-message (text)
  "Auto-set goal from first user message if goal is not already set."
  (unless (templedb-agent--get-goal-text)
    ;; Use first sentence or first 120 chars as goal
    (let ((goal (if (string-match "[.!?]\s" text)
                    (substring text 0 (1+ (match-beginning 0)))
                  (if (> (length text) 120)
                      (concat (substring text 0 120) "...")
                    text))))
      (templedb-agent--set-goal goal))))

(defun templedb-agent--build-context-payload ()
  "Build context payload from current config for sending to the service.
Includes goal text and per-project context items."
  (let ((projects-payload '())
        (goal (templedb-agent--get-goal-text)))
    (dolist (slug (or templedb-agent--projects
                      (when templedb-agent--project
                        (list templedb-agent--project))))
      (let* ((items (cdr (assoc slug templedb-agent--context-config)))
             (item-obj '()))
        (dolist (pair items)
          (push (cons (symbol-name (car pair)) (if (cdr pair) t :json-false))
                item-obj))
        (push `((slug . ,slug) (items . ,item-obj)) projects-payload)))
    (let ((payload `((projects . ,(vconcat (nreverse projects-payload)))
                      (permission_mode . ,templedb-agent-permission-mode))))
      (when goal
        (push (cons 'goal goal) payload))
      (when templedb-agent-default-model
        (push (cons 'model templedb-agent-default-model) payload))
      ;; An isolated agent stands in its own edit workspace rather than the
      ;; project's repo path, so its writes cannot collide with another
      ;; agent's tree. `_resolve_cwd' checks `cwd' before anything else.
      (when (and templedb-agent--workspace
                 (file-directory-p templedb-agent--workspace))
        (push (cons 'cwd templedb-agent--workspace) payload))
      payload)))

(defun templedb-agent-add-project (project)
  "Add PROJECT to the session context."
  (interactive
   (list (completing-read "Add project: " (templedb-agent--project-slugs) nil nil)))
  (unless (member project templedb-agent--projects)
    (push project templedb-agent--projects)
    (templedb-agent--ensure-context-config project)
    (templedb-agent--render-context-section)
    (message "Added %s to context" project)))

(defun templedb-agent-remove-project (project)
  "Remove PROJECT from the session context."
  (interactive
   (list (completing-read "Remove project: " templedb-agent--projects nil t)))
  (setq templedb-agent--projects (delete project templedb-agent--projects))
  (setq templedb-agent--context-config
        (assoc-delete-all project templedb-agent--context-config))
  (when (equal project templedb-agent--project)
    (setq templedb-agent--project (car templedb-agent--projects)))
  (templedb-agent--render-context-section)
  (message "Removed %s from context" project))

(defun templedb-agent-toggle-context-item ()
  "Toggle a context item on/off for a project."
  (interactive)
  (let* ((project (if (= (length templedb-agent--projects) 1)
                      (car templedb-agent--projects)
                    (completing-read "Project: " templedb-agent--projects nil t)))
         (items (cdr (assoc project templedb-agent--context-config)))
         (choices (mapcar (lambda (pair)
                           (let* ((key (car pair))
                                  (label (cdr pair))
                                  (val (alist-get key items)))
                             (format "[%s] %s" (if val "X" " ") label)))
                         templedb-agent--context-items))
         (choice (completing-read "Toggle: " choices nil t))
         (idx (cl-position choice choices :test #'equal))
         (key (car (nth idx templedb-agent--context-items))))
    (let ((entry (assoc project templedb-agent--context-config)))
      (when entry
        (setf (alist-get key (cdr entry)) (not (alist-get key (cdr entry))))))
    (templedb-agent--render-context-section)
    (message "Toggled %s for %s" (cdr (nth idx templedb-agent--context-items)) project)))

(defun templedb-agent-list-context ()
  "Show current context projects."
  (interactive)
  (message "Context: %s"
           (mapconcat #'identity (or templedb-agent--projects '("(none)")) ", ")))

(defun templedb-agent-add-buffer ()
  "Add current buffer file to agent context."
  (interactive)
  (let ((file (buffer-file-name)))
    (if file
        (templedb-agent--add-message "Context" (format "File: %s" file))
      (user-error "Buffer has no file"))))

(defun templedb-agent-add-region (start end)
  "Add selected region to agent context."
  (interactive "r")
  (let ((text (buffer-substring-no-properties start end))
        (file (or (buffer-file-name) (buffer-name))))
    (templedb-agent--add-message
     "Context"
     (format "Selection from %s:\n#+begin_src\n%s\n#+end_src" file text))))

(defun templedb-agent-ask-about-point ()
  "Ask the agent about the thing at point."
  (interactive)
  (let* ((sym (thing-at-point 'symbol t))
         (file (or (buffer-file-name) (buffer-name)))
         (line (line-number-at-pos))
         (agent-buf (seq-find
                     (lambda (b) (with-current-buffer b
                                   (and (eq major-mode 'templedb-agent-mode)
                                        templedb-agent--session-id)))
                     (buffer-list))))
    (unless agent-buf (user-error "No active Temple Agent session"))
    (unless sym (user-error "No symbol at point"))
    (with-current-buffer agent-buf
      (let ((q (format "What is `%s` at %s:%d?" sym file line)))
        (templedb-agent--enter-exchange q)
        (templedb-agent--send
         "message.send"
         `((session_id . ,templedb-agent--session-id)
           (content . ,q))
         (lambda (_result) nil))))
    (switch-to-buffer-other-window agent-buf)))

;;;; Work log viewer

;; The log is a read-only org buffer like the roster, and for a long
;; while it was the only one of the two with no keys and no guide:
;; `SPC a T A L' rendered it once and left you with org-mode's
;; bindings, so narrowing to a project or widening the entry count
;; meant re-invoking the command with a prefix argument and knowing
;; that was a thing it took.  The keymap and the `?' guide below close
;; that; the hint line in the header makes the keys discoverable
;; without reading either.

(defconst templedb-agent--work-log-buffer "*Temple Agent Work Log*")

(defvar-local templedb-agent--work-log-project nil
  "Project slug the work log is filtered to, or nil for every project.")

(defvar-local templedb-agent--work-log-limit 50
  "How many work log entries to ask `ai agent log' for.")

(defconst templedb-agent--work-log-tools
  '(("templedb ai agent log --limit N"
     "The command this buffer renders. Newest completed run first,
every project.")
    ("templedb ai agent log --project SLUG --limit N"
     "One project's runs — what `P' does from in here.")
    ("templedb --json ai agent fleet"
     "Live state instead of history: every session bucketed by who is
blocked on whom. `R' opens it in Emacs.")
    ("templedb ai agent sessions --recent-days N --limit N"
     "Flat session list, and the way to get session *ids* — the work
log prints a project and a cost but never an id."))
  "CLI forms behind the work log buffer, as (COMMAND DESCRIPTION).
Same contract as `templedb-agent--fleet-tools': the guide renders this
rather than spelling the commands out in prose twice.")

(defun templedb-agent--work-log-tools-text (&optional indent)
  "Render `templedb-agent--work-log-tools' as plain text, INDENT spaces in."
  (let ((pad (make-string (or indent 0) ?\s)))
    (mapconcat
     (lambda (tool)
       (concat pad (car tool) "\n"
               (mapconcat (lambda (l) (concat pad "    " l))
                          (split-string (cadr tool) "\n" t) "\n")))
     templedb-agent--work-log-tools "\n\n")))

(defun templedb-agent--work-log-render ()
  "Re-run `ai agent log' and redraw the work log buffer.
Must be called from the work log buffer: the project filter and the
entry limit are buffer-local, and the `with-temp-buffer' below would
not see them."
  (let* ((project templedb-agent--work-log-project)
         (limit templedb-agent--work-log-limit)
         (args (append (list "ai" "agent" "log")
                       (when project (list "--project" project))
                       (list "--limit" (number-to-string limit))))
         (output (with-temp-buffer
                   (apply #'call-process templedb-agent-executable
                          nil t nil args)
                   (buffer-string)))
         (inhibit-read-only t))
    (erase-buffer)
    (insert "#+TITLE: Temple Agent Work Log\n")
    (insert (format "#+SUBTITLE: %s · newest %d\n"
                    (if project (format "Project: %s" project)
                      "Every project")
                    limit))
    (insert (format "#+DATE: %s\n" (format-time-string "%Y-%m-%d %H:%M")))
    ;; An org comment, so it dims into the header instead of competing
    ;; with the entries, while still being the first line you read.
    ;; `?' is the long form of the same list.
    ;;
    ;; Resolved through `substitute-command-keys' rather than spelled
    ;; out, for the same reason the guide is: under evil the plain keys
    ;; are vim's, so a hardcoded "g refresh · ? help" would name two
    ;; keys that search and prefix instead. This runs after the mode is
    ;; on, so the maps it reads are the ones the reader actually has.
    (insert (substitute-command-keys
             (concat "# \\[templedb-agent-work-log-refresh] refresh"
                     " · \\[templedb-agent-work-log-filter-project] project"
                     " · \\[templedb-agent-work-log-set-limit] limit"
                     " · \\[templedb-agent-work-log-next]/"
                     "\\[templedb-agent-work-log-previous] entry"
                     " · \\[templedb-agent-work-log-open-roster] project roster"
                     " · \\[templedb-agent-roster] full roster"
                     " · \\[templedb-agent-work-log-guide] help\n\n")))
    (if (string-match-p "No work log" output)
        (insert "No entries yet. Work log entries are created automatically\nwhen agent runs complete.\n")
      ;; Parse the CLI output into Org headings
      (let ((lines (split-string output "\n" t)))
        (dolist (line lines)
          (cond
           ;; Timestamp line: [2026-07-28 12:34] bza (completed $0.0234)
           ((string-match "^\\[\\([^]]+\\)\\] \\([^ ]+\\) (\\(.*\\))" line)
            ;; The slug rides along as a text property so RET has
            ;; something to act on without re-parsing the heading.
            (let ((slug (match-string 2 line)))
              (insert (propertize
                       (format "* %s — %s (%s)\n"
                               slug
                               (match-string 1 line)
                               (match-string 3 line))
                       'templedb-work-log-project slug))))
           ;; Question line
           ((string-match "^  Q: \\(.*\\)" line)
            (insert (format "  *Q:* %s\n" (match-string 1 line))))
           ;; Summary line
           ((string-match "^  \\(.*\\)" line)
            (insert (format "  %s\n" (match-string 1 line))))
           (t (insert "\n"))))))
    (goto-char (point-min))))

(defun templedb-agent--work-log-check-buffer ()
  "Signal unless the current buffer is the work log."
  (unless (derived-mode-p 'templedb-agent-work-log-mode)
    (user-error "Not in the Temple Agent work log")))

(defun templedb-agent-work-log-refresh ()
  "Re-fetch and redraw the work log."
  (interactive)
  (templedb-agent--work-log-check-buffer)
  (templedb-agent--work-log-render))

(defun templedb-agent-work-log-filter-project (project)
  "Filter the work log to PROJECT, or clear the filter with empty input."
  (interactive
   (list (completing-read "Project (empty = all): "
                          (templedb-agent--project-slugs) nil nil)))
  (templedb-agent--work-log-check-buffer)
  (setq templedb-agent--work-log-project
        (and (not (string-empty-p project)) project))
  (templedb-agent--work-log-render))

(defun templedb-agent-work-log-set-limit (limit)
  "Show the newest LIMIT work log entries."
  (interactive
   (list (read-number "Entries: " templedb-agent--work-log-limit)))
  (templedb-agent--work-log-check-buffer)
  (setq templedb-agent--work-log-limit (max 1 (truncate limit)))
  (templedb-agent--work-log-render))

(defun templedb-agent-work-log-next ()
  "Move to the next work log entry."
  (interactive)
  (outline-next-visible-heading 1))

(defun templedb-agent-work-log-previous ()
  "Move to the previous work log entry."
  (interactive)
  (outline-previous-visible-heading 1))

(defun templedb-agent--work-log-project-at-point ()
  "Project slug of the entry at or above point, or nil."
  (or (get-text-property (line-beginning-position)
                         'templedb-work-log-project)
      (save-excursion
        (beginning-of-line)
        (and (re-search-backward "^\\* " nil t)
             (get-text-property (point) 'templedb-work-log-project)))))

(defun templedb-agent-work-log-open-roster ()
  "Open the roster scoped to the project of the entry at point.
`ai agent log' prints a project and a cost but no session id, so the
honest jump from an entry is that project's roster rather than a
session this buffer cannot name."
  (interactive)
  (let ((project (templedb-agent--work-log-project-at-point)))
    (templedb-agent-roster)
    (when project
      (with-current-buffer templedb-agent--roster-buffer
        (setq templedb-agent--roster-project project)
        (templedb-agent-roster-refresh))
      (message "Roster filtered to %s" project))))

(defun templedb-agent--work-log-key-lines ()
  "Key/action lines for the guide, resolved against the live keymaps.
Must run in the work log buffer: `substitute-command-keys' reads the
*active* maps, which is what makes this report the evil aliases to an
evil user and the plain bindings to everyone else."
  (mapcar
   (lambda (pair)
     (cons (substitute-command-keys (format "\\[%s]" (car pair)))
           (cdr pair)))
   '((templedb-agent-work-log-refresh . "re-run `ai agent log' and redraw")
     (templedb-agent-work-log-filter-project . "scope to one project (empty input clears it)")
     (templedb-agent-work-log-set-limit . "how many entries to fetch")
     (templedb-agent-work-log-next . "next entry")
     (templedb-agent-work-log-previous . "previous entry")
     (templedb-agent-work-log-open-roster . "roster for the project on this entry")
     (templedb-agent-roster . "the full roster, unfiltered")
     (templedb-agent-work-log-guide . "this guide")
     (quit-window . "quit"))))

(defun templedb-agent-work-log-guide ()
  "Show what every work log key does, and the CLI behind this buffer.
The key column is read out of the keymaps that are live *here*, so it
shows the bindings this config actually has rather than the ones the
source happens to list."
  (interactive)
  (templedb-agent--work-log-check-buffer)
  (let ((keys (templedb-agent--work-log-key-lines))
        (evil (bound-and-true-p evil-local-mode))
        (project templedb-agent--work-log-project)
        (limit templedb-agent--work-log-limit))
    (with-help-window "*Temple Agent Work Log Guide*"
      (with-current-buffer standard-output
        (insert "Temple Agent Work Log\n")
        (insert "=====================\n\n")
        (insert "What the fleet has actually been doing: one entry per completed\n"
                "run, newest first, with the prompt that started it, the tools it\n"
                "reached for and what it cost. The buffer renders\n"
                "`templedb ai agent log', so it and the CLI cannot drift into two\n"
                "accounts of the same history.\n\n")
        (insert (format "Showing: %s, newest %d.\n\n"
                        (or project "every project") limit))
        (insert "Keys\n----\n")
        (when evil
          (insert "(evil is on, so these are the motion-state aliases; the plain\n"
                  "bindings n g ? are left to vim and still search and move.)\n"))
        (dolist (k keys)
          (insert (format "  %-8s %s\n" (car k) (cdr k))))
        (insert "  TAB      fold the entry at point (org-mode's own key)\n")
        (insert "\nHistory, not state\n")
        (insert   "------------------\n")
        (insert "An entry lands when a run *completes*, so a session that is still\n"
                "working, or interrupted, or blocked on a question, is not in here\n"
                "at all — that is what the roster is for, and why RET and R both\n"
                "lead there. Cost is per run, so a project's spend is the sum of\n"
                "its entries rather than anything this buffer prints.\n")
        (insert "\nFrom a shell\n")
        (insert   "------------\n")
        (insert (templedb-agent--work-log-tools-text 2))
        (insert "\n")))))

(defvar templedb-agent-work-log-mode-map
  (let ((map (make-sparse-keymap)))
    (define-key map (kbd "g")   #'templedb-agent-work-log-refresh)
    (define-key map (kbd "P")   #'templedb-agent-work-log-filter-project)
    (define-key map (kbd "L")   #'templedb-agent-work-log-set-limit)
    (define-key map (kbd "n")   #'templedb-agent-work-log-next)
    (define-key map (kbd "p")   #'templedb-agent-work-log-previous)
    (define-key map (kbd "RET") #'templedb-agent-work-log-open-roster)
    (define-key map (kbd "R")   #'templedb-agent-roster)
    (define-key map (kbd "?")   #'templedb-agent-work-log-guide)
    (define-key map (kbd "q")   #'quit-window)
    map)
  "Keymap for `templedb-agent-work-log-mode'.
Single letters are safe to take here because the buffer is read-only:
the org-mode self-insert bindings they shadow could only ever have
errored.  Under evil the state maps outrank this one, so see
`templedb-agent--work-log-evil-setup' for the aliases that take over
there.")

;; Same collision as the roster's, for the same reason: evil's state
;; maps live in `emulation-mode-map-alists' and so beat a major-mode
;; map.  n (search-next), g (the gg prefix) and ? (search-backward)
;; belong to vim and are not stolen back; each shadowed command gets a
;; second key motion state leaves alone instead.
(defun templedb-agent--work-log-evil-setup ()
  "Bind the work log's commands to keys evil's motion state leaves free."
  (dolist (b '(("g r" templedb-agent-work-log-refresh)    ; was g
               ("g ?" templedb-agent-work-log-guide)      ; ? is evil search
               ("C-n" templedb-agent-work-log-next)       ; was n
               ("C-p" templedb-agent-work-log-previous)
               ("p"   templedb-agent-work-log-previous)
               ("P"   templedb-agent-work-log-filter-project)
               ("L"   templedb-agent-work-log-set-limit)
               ("RET" templedb-agent-work-log-open-roster)
               ("R"   templedb-agent-roster)
               ("q"   quit-window)))
    (evil-define-key* '(motion normal) templedb-agent-work-log-mode-map
                      (kbd (nth 0 b)) (nth 1 b))))

(with-eval-after-load 'evil
  (templedb-agent--work-log-evil-setup))

(define-derived-mode templedb-agent-work-log-mode org-mode "TAgent-Log"
  "Major mode for the Temple Agent work log.

\\{templedb-agent-work-log-mode-map}"
  (setq-local buffer-read-only t)
  ;; Picks up the auxiliary map above — including after a bare
  ;; `load-file' of this file over a live work log buffer, where evil's
  ;; own `after-change-major-mode-hook' normalisation never re-runs.
  (when (fboundp 'evil-normalize-keymaps)
    (evil-normalize-keymaps)))

(defun templedb-agent-work-log (&optional project)
  "Show the agent work log as an Org buffer.
With a prefix argument, prompt for a PROJECT slug to filter to.  A bare
call keeps whatever filter the buffer already has, so re-running this
command does not silently undo a filter set from inside the buffer."
  (interactive
   (list (when current-prefix-arg
           (completing-read "Project: " (templedb-agent--project-slugs) nil t))))
  (let ((buf (get-buffer-create templedb-agent--work-log-buffer)))
    (with-current-buffer buf
      (unless (derived-mode-p 'templedb-agent-work-log-mode)
        (templedb-agent-work-log-mode))
      (when project (setq templedb-agent--work-log-project project))
      (templedb-agent--work-log-render))
    (display-buffer buf)))

;;;; Major mode

(defvar templedb-agent-mode-map
  (let ((map (make-sparse-keymap)))
    (define-key map (kbd "C-c C-c") #'templedb-agent-send)
    (define-key map (kbd "C-c C-k") #'templedb-agent-cancel)
    (define-key map (kbd "C-c C-r") #'templedb-agent-resume)
    (define-key map (kbd "C-c C-q") #'templedb-agent-close)
    (define-key map (kbd "C-c C-s") #'templedb-agent-save-user-sections)
    (define-key map (kbd "C-c u")   #'templedb-agent-remove-entry-at-point)
    (define-key map (kbd "C-c C-l") #'templedb-agent-reload-from-checkout)
    (define-key map (kbd "C-c C-n") #'templedb-agent-focus-prompt)
    map)
  "Keymap for `templedb-agent-mode'.")

(define-derived-mode templedb-agent-mode org-mode "TAgent"
  "Major mode for Temple Agent sessions."
  (setq-local buffer-read-only nil)
  (setq-local undo-outer-limit 50000000)
  (visual-line-mode 1)
  (setq-local word-wrap t)
  (setq-local truncate-lines nil)
  ;; Mode-line shows session info + a compact section-state badge.
  ;; The badge tallies open agent-owned entries so the user knows at a
  ;; glance whether state has accumulated they should look at.
  ;;   F:n  findings   T:n  open (not-done) todos
  ;;   Q:n  unanswered questions   D:n  dynamic sections
  ;; Zero-count categories are omitted to keep the line tight; if
  ;; every category is empty, the badge disappears entirely.
  (setq mode-line-buffer-identification
        '(:eval (format "TAgent #%s %s [%s]%s"
                        (or templedb-agent--session-id "?")
                        (or templedb-agent--project "")
                        (or templedb-agent--status "?")
                        (templedb-agent--modeline-section-badge))))
  (setq header-line-format '(:eval (templedb-agent--activity-line)))
  (use-local-map (make-composed-keymap
                  templedb-agent-mode-map org-mode-map))
  ;; User sections auto-save on idle + kill-buffer, never on run events.
  (templedb-agent--install-autosave)
  ;; Alerts are about runs you are NOT watching, so the watcher starts
  ;; the first time an agent buffer exists rather than at load time —
  ;; loading this file should not spawn a file-notify watch. Skipped
  ;; under `noninteractive' so the ERT suite, which activates this mode
  ;; in a temp buffer, neither watches a directory nor fires a desktop
  ;; notification.
  (unless (or noninteractive templedb-agent-alerts-mode)
    (templedb-agent-alerts-mode 1)))

;;;; Timer

(defun templedb-agent--start-timer ()
  "Start the timer that keeps the status line moving."
  ;; Stop first: `--stop-timer' clears the start time. The other order
  ;; cleared the one just set, so no elapsed time was ever shown.
  (templedb-agent--stop-timer)
  (setq templedb-agent--run-start-time (current-time))
  (let ((buf (current-buffer)))
    (setq templedb-agent--run-timer
          (run-with-timer
           1 1
           (lambda ()
             (when (buffer-live-p buf)
               (with-current-buffer buf (force-mode-line-update))))))))

(defun templedb-agent--stop-timer ()
  "Stop the elapsed time timer."
  (when templedb-agent--run-timer
    (cancel-timer templedb-agent--run-timer)
    (setq templedb-agent--run-timer nil))
  (when templedb-agent--run-start-time
    (setq templedb-agent--last-run-seconds
          (float-time (time-since templedb-agent--run-start-time))))
  (setq templedb-agent--run-start-time nil))

;;;; Status line
;;
;; One line at the top of the window, whatever is scrolled into view:
;; whose turn it is, what is running, and for how long. The `Now' section
;; says some of this, but it scrolls away and never said for how long, so
;; a five-minute wait and a hang looked the same.

(defun templedb-agent--activity-note (type summary data)
  "Record what event TYPE, with SUMMARY and DATA, says the agent is doing."
  (let ((id (alist-get 'tool_id data))
        (now (current-time)))
    (cl-flet ((phase (p) (setq templedb-agent--activity-phase p
                               templedb-agent--activity-since now)))
      (pcase type
        ((or "run.started" "run.completed" "run.failed" "run.interrupted")
         (setq templedb-agent--activity-tools nil)
         (phase 'thinking))
        ((or "assistant.started" "assistant.delta")
         (unless (eq templedb-agent--activity-phase 'writing) (phase 'writing)))
        ("assistant.completed" (phase 'thinking))
        ("tool.started"
         (setq templedb-agent--activity-tools
               (append templedb-agent--activity-tools
                       (list (list :id id :name (or (alist-get 'tool_name data) "tool")
                                   :label (or summary "") :start now
                                   :limit (alist-get 'tool_limit data))))))
        ((or "tool.completed" "tool.failed")
         (setq templedb-agent--activity-tools
               (cl-remove id templedb-agent--activity-tools
                          :key (lambda (tool) (plist-get tool :id)) :test #'equal))
         (unless templedb-agent--activity-tools (phase 'thinking)))))
    (force-mode-line-update)))

(defun templedb-agent--duration (seconds)
  "SECONDS as \"45s\", \"3m 05s\" or \"1h 02m\"."
  (let ((s (max 0 (floor seconds))))
    (cond ((< s 60) (format "%ds" s))
          ((< s 3600) (format "%dm %02ds" (/ s 60) (mod s 60)))
          (t (format "%dh %02dm" (/ s 3600) (/ (mod s 3600) 60))))))

(defun templedb-agent--activity-bar (elapsed limit)
  "Ten cells showing how much of LIMIT seconds ELAPSED has used."
  (let ((full (min 10 (floor (* 10 (/ (float elapsed) limit))))))
    (concat (make-string full ?█) (make-string (- 10 full) ?░))))

(defun templedb-agent--activity-step ()
  "Return (TEXT . FACE) for the step in progress."
  (let* ((tool (car templedb-agent--activity-tools))
         (more (1- (length templedb-agent--activity-tools)))
         (start (or (plist-get tool :start) templedb-agent--activity-since))
         (elapsed (if start (float-time (time-since start)) 0))
         (time (templedb-agent--duration elapsed)))
    (if (not tool)
        (cons (format "%s · %s"
                      (if (eq templedb-agent--activity-phase 'writing) "Writing" "Thinking")
                      time)
              'mode-line-emphasis)
      (let* ((label (plist-get tool :label))
             (limit (plist-get tool :limit))
             ;; "Bash(Run the tests)" is written for the tool log.
             (what (if (string-match "\\`[A-Za-z]+(\\(\\(?:.\\|\n\\)*\\))\\'" label)
                       (match-string 1 label)
                     label))
             (what (truncate-string-to-width
                    (replace-regexp-in-string "\n.*" "" what) 60 nil nil "…")))
        (if (string-suffix-p "ask_user" (plist-get tool :name))
            (cons (format "Waiting for YOUR answer · %s" time) 'warning)
          (cons (concat
                 (if (string-match-p "\\`[Ww]ait" what) "" "Running: ")
                 what " · " time
                 ;; A limit, not a forecast, so it is named as one.
                 (when (and (numberp limit) (> limit 0) (>= elapsed 5))
                   (format " %s of %s allowed"
                           (templedb-agent--activity-bar elapsed limit)
                           (templedb-agent--duration limit)))
                 (when (> more 0) (format " · +%d more" more)))
                'mode-line-emphasis))))))

(defun templedb-agent--activity-line ()
  "The status line: whose turn it is, and what is taking the time."
  (let* ((line
          (cond
           (templedb-agent--run-active
            (let ((step (templedb-agent--activity-step))
                  (run (if templedb-agent--run-start-time
                           (float-time (time-since templedb-agent--run-start-time)) 0)))
              (propertize
               (format " %s Claude is working · %s · whole turn %s"
                       ;; Moves once a second: if it stops, so has Emacs.
                       (aref ["◐" "◓" "◑" "◒"] (mod (floor run) 4))
                       (car step) (templedb-agent--duration run))
               'face (cdr step))))
           ((member templedb-agent--status '("failed" "login_required"))
            (propertize " ✖ Stopped with an error · see Now below" 'face 'error))
           ((equal templedb-agent--status "running")
            " ○ Running in another process")
           (t
            (propertize
             (concat (if (equal templedb-agent--status "interrupted")
                         " ■ Interrupted · your turn"
                       " ● Your turn")
                     (when templedb-agent--last-run-seconds
                       (format " · last turn took %s"
                               (templedb-agent--duration templedb-agent--last-run-seconds))))
             'face 'success)))))
    ;; A summary may hold a percent sign, which a header line would expand.
    (replace-regexp-in-string "%" "%%" line t t)))

;;;; Prompt navigation

;; A session is one buffer: one org file, one window, the whole thing in
;; `templedb-agent--section-order' from Guide down to Scratch. There used
;; to be a `templedb-agent-layout' on top of this — indirect buffers
;; narrowed to spans of sections, laid out as three windows — and it is
;; gone deliberately. Panes bought a split view at the price of a view
;; layer: every section re-render had to re-narrow every pane, a full
;; `--render-buffer' collapsed all of them, the fresh-write highlight was
;; invisible in them, and each one needed a parallel keymap whose commands
;; delegated back to the base. Use `C-x 3` and `C-c C-n` instead — Emacs
;; already splits windows, and the one thing the layout gave that plain
;; windows do not is "put point where I type", which is below.

(defun templedb-agent--prompt-point ()
  "Position in this buffer where typing a prompt should start.

The end of the Next Prompt body, clamped to the start of the body
proper: text typed on the heading line is not part of the prompt, and
`templedb-agent-send' would report an empty one."
  (save-restriction
    (widen)
    (when-let ((body-start (templedb-agent--section-body-start 'next-prompt)))
      (save-excursion
        (goto-char (templedb-agent--section-end 'next-prompt))
        (skip-chars-backward " \t\n")
        (max (point) body-start)))))

;;;###autoload
(defun templedb-agent-focus-prompt ()
  "Move point to the end of the Next Prompt body, ready to type."
  (interactive)
  (unless (derived-mode-p 'templedb-agent-mode)
    (user-error "Not a Temple Agent buffer"))
  (when-let ((pos (templedb-agent--prompt-point)))
    (goto-char pos)
    (when-let ((win (get-buffer-window (current-buffer))))
      (set-window-point win pos))))

(defun templedb-agent--show-prompt ()
  "Put the cursor in Next Prompt, with Goal and Context above it.
For when a session opens. Every window on this buffer is placed so the
prompt is near the bottom, which leaves the rest to what precedes it."
  (templedb-agent-focus-prompt)
  (let ((pos (point))
        (goal (templedb-agent--find-section 'goal)))
    (dolist (win (get-buffer-window-list nil nil t))
      (with-selected-window win
        (goto-char pos)
        (recenter -6)
        ;; A short window: give the lines below the prompt up first.
        (when (and goal (< goal (window-start)))
          (recenter -2))))))


;;;; Notifications

(defun templedb-agent--notify-if-hidden (message)
  "Show MESSAGE as notification if the agent buffer is not visible."
  (unless (get-buffer-window (current-buffer))
    (message "Temple Agent: %s (session #%s)"
             message (or templedb-agent--session-id "?"))))

;;;; Filesystem alerts

;; TempleDB drops one JSON file per terminal/blocked agent event into
;; `templedb-agent-alert-dir' (producer: src/agent/alerts.py). This
;; watcher turns each new file into a desktop notification.
;;
;; Why not key off the event stream we already receive: that stream only
;; exists while this Emacs owns the agent process. A run launched from a
;; shell, from cron, or before the last Emacs restart finishes with
;; nobody listening — and "the agent is done" is exactly the message you
;; want once you have walked away from the buffer. The directory is the
;; shared channel. `templedb-agent--notify-if-hidden' above is
;; independent of it and stays: that one is an in-buffer courtesy for a
;; session this Emacs is running.
;;
;; The watcher rescans the directory on any notification rather than
;; trusting the reported action. The producer writes a tempfile and
;; renames it, which surfaces as `created', `changed' or `renamed'
;; depending on the backend (inotify reports the rename pair,
;; gfilenotify does not); a rescan keyed on a seen-table is immune to
;; the difference.

(defcustom templedb-agent-alert-dir
  (expand-file-name "~/.local/share/templedb/alerts")
  "Directory watched for agent alert drop-files.
Must match `AGENT_ALERT_DIR' on the TempleDB side, which
`TEMPLEDB_AGENT_ALERT_DIR' overrides."
  :type 'directory
  :group 'templedb-agent)

(defcustom templedb-agent-alert-method 'desktop
  "How to deliver an agent alert.
- `desktop': an OS notification via D-Bus, falling back to
  `notify-send', falling back to the echo area.
- `echo': echo area only.
- nil: deliver nothing — alerts are still collected for
  `templedb-agent-alerts-show'."
  :type '(choice (const :tag "Desktop notification" desktop)
                 (const :tag "Echo area" echo)
                 (const :tag "Silent" nil))
  :group 'templedb-agent)

(defcustom templedb-agent-alert-kinds '("done" "failed" "ask" "login")
  "Alert kinds that get delivered. Others are collected only.
The producer writes `done', `failed', `interrupted', `ask', `login' and
`rate_limited'."
  :type '(repeat string)
  :group 'templedb-agent)

(defcustom templedb-agent-alert-replay-on-start nil
  "If non-nil, deliver alerts already on disk when the watch starts.
Off by default: the directory keeps a window of recent alerts, so
replaying it at every Emacs start is noise rather than news."
  :type 'boolean
  :group 'templedb-agent)

(defcustom templedb-agent-alert-poll-interval nil
  "Seconds between fallback directory polls, or nil for notify-only.
Set this when file notification is unavailable — some network and FUSE
filesystems — and the watch will also rescan on a timer."
  :type '(choice (const :tag "Notify only" nil) (number :tag "Seconds"))
  :group 'templedb-agent)

(defconst templedb-agent--alert-schema 1
  "Highest payload schema this client understands.
A file declaring a newer one is skipped rather than guessed at.")

(defconst templedb-agent--alert-log-max 200
  "How many delivered alerts `templedb-agent--alert-log' retains.")

(defvar templedb-agent--alert-watch nil
  "File-notify descriptor for the alert directory, or nil.")

(defvar templedb-agent--alert-timer nil
  "Fallback poll timer for the alert directory, or nil.")

(defvar templedb-agent--alert-debounce nil
  "Pending debounce timer, or nil. One write can fire several events.")

(defvar templedb-agent--alert-seen (make-hash-table :test 'equal)
  "Alert basenames already handled, so a rescan never repeats one.")

(defvar templedb-agent--alert-log nil
  "Alerts seen this session, newest first.")

(defun templedb-agent--alert-files ()
  "Alert files in `templedb-agent-alert-dir', oldest first.
Names are timestamp-prefixed by the producer, so string order is time
order."
  (when (file-directory-p templedb-agent-alert-dir)
    (sort (directory-files templedb-agent-alert-dir t "\\.json\\'" t)
          #'string<)))

(defun templedb-agent--alert-read (path)
  "Parse the alert at PATH. Returns an alist, or nil if unusable."
  (condition-case err
      (let* ((json-object-type 'alist)
             (json-array-type 'list)
             (payload (with-temp-buffer
                        (insert-file-contents path)
                        (goto-char (point-min))
                        (json-read))))
        (if (> (or (alist-get 'schema payload) 0) templedb-agent--alert-schema)
            (progn
              (message "Temple Agent: alert %s has schema %s (we speak %s); skipped"
                       (file-name-nondirectory path)
                       (alist-get 'schema payload)
                       templedb-agent--alert-schema)
              nil)
          payload))
    (error
     (message "Temple Agent: unreadable alert %s: %s"
              (file-name-nondirectory path) (error-message-string err))
     nil)))

(defun templedb-agent--alert-desktop (title body urgency)
  "Raise an OS notification for TITLE/BODY at URGENCY.
Returns non-nil if something was actually delivered, so the caller can
fall back to the echo area."
  (or (and (fboundp 'dbus-get-unique-name)
           (require 'notifications nil t)
           (ignore-errors
             (notifications-notify :title title
                                   :body body
                                   :app-name "Temple Agent"
                                   :urgency (intern urgency))
             t))
      (and (executable-find "notify-send")
           (ignore-errors
             ;; Destination 0: discard output and do not wait. A
             ;; notification daemon that hangs must not hang Emacs.
             (call-process "notify-send" nil 0 nil
                           "--app-name" "Temple Agent"
                           "--urgency" urgency
                           title body)
             t))))

(defun templedb-agent--alert-deliver (alert)
  "Collect ALERT and deliver it per `templedb-agent-alert-method'."
  (let* ((kind (or (alist-get 'kind alert) "done"))
         (title (or (alist-get 'title alert) "Temple Agent"))
         (body (or (alist-get 'body alert) ""))
         (urgency (or (alist-get 'urgency alert) "normal"))
         (one-line (car (split-string body "\n"))))
    (push alert templedb-agent--alert-log)
    (when (> (length templedb-agent--alert-log) templedb-agent--alert-log-max)
      (setcdr (nthcdr (1- templedb-agent--alert-log-max)
                      templedb-agent--alert-log)
              nil))
    (when (member kind templedb-agent-alert-kinds)
      (pcase templedb-agent-alert-method
        ('desktop (or (templedb-agent--alert-desktop title body urgency)
                      (message "Temple Agent: %s — %s" title one-line)))
        ('echo (message "Temple Agent: %s — %s" title one-line))
        (_ nil)))))

(defun templedb-agent--alert-scan (&optional deliver)
  "Mark every alert file seen, delivering the new ones when DELIVER.
With DELIVER nil this is a seed: it establishes \"already handled\" for
what is on disk without notifying about any of it."
  (dolist (path (templedb-agent--alert-files))
    (let ((name (file-name-nondirectory path)))
      (unless (gethash name templedb-agent--alert-seen)
        ;; Marked seen before the read, not after: the write is atomic,
        ;; so a parse failure is a genuinely bad file and retrying it on
        ;; every future scan would warn forever.
        (puthash name t templedb-agent--alert-seen)
        (when deliver
          (when-let ((alert (templedb-agent--alert-read path)))
            (templedb-agent--alert-deliver alert)))))))

(defun templedb-agent--alert-forget-missing ()
  "Drop seen-table entries whose file the producer has pruned.
Safe because alert names are unique — a pruned name never returns."
  (let ((live (mapcar #'file-name-nondirectory
                      (templedb-agent--alert-files))))
    (maphash (lambda (name _v)
               (unless (member name live)
                 (remhash name templedb-agent--alert-seen)))
             templedb-agent--alert-seen)))

(defun templedb-agent--alert-flush ()
  "Deliver pending alerts and tidy the seen-table."
  (setq templedb-agent--alert-debounce nil)
  (templedb-agent--alert-scan t)
  (templedb-agent--alert-forget-missing))

(defun templedb-agent--alert-fs-callback (_event)
  "Schedule a rescan. EVENT's action is deliberately ignored."
  (unless templedb-agent--alert-debounce
    (setq templedb-agent--alert-debounce
          (run-with-timer 0.2 nil #'templedb-agent--alert-flush))))

(defun templedb-agent--alert-watch-stop ()
  "Tear down the alert watch, timers included."
  (when templedb-agent--alert-watch
    (ignore-errors (file-notify-rm-watch templedb-agent--alert-watch))
    (setq templedb-agent--alert-watch nil))
  (when templedb-agent--alert-timer
    (cancel-timer templedb-agent--alert-timer)
    (setq templedb-agent--alert-timer nil))
  (when templedb-agent--alert-debounce
    (cancel-timer templedb-agent--alert-debounce)
    (setq templedb-agent--alert-debounce nil)))

(defun templedb-agent--alert-watch-start ()
  "Start watching `templedb-agent-alert-dir'."
  (templedb-agent--alert-watch-stop)
  (unless (file-directory-p templedb-agent-alert-dir)
    (ignore-errors (make-directory templedb-agent-alert-dir t)))
  (if (not (file-directory-p templedb-agent-alert-dir))
      (message "Temple Agent: alert dir %s unavailable; alerts off"
               templedb-agent-alert-dir)
    (clrhash templedb-agent--alert-seen)
    (templedb-agent--alert-scan templedb-agent-alert-replay-on-start)
    (setq templedb-agent--alert-watch
          (ignore-errors
            (file-notify-add-watch templedb-agent-alert-dir '(change)
                                   #'templedb-agent--alert-fs-callback)))
    (when templedb-agent-alert-poll-interval
      (setq templedb-agent--alert-timer
            (run-with-timer templedb-agent-alert-poll-interval
                            templedb-agent-alert-poll-interval
                            #'templedb-agent--alert-flush)))
    (unless (or templedb-agent--alert-watch templedb-agent-alert-poll-interval)
      (message "Temple Agent: file notification unavailable for %s; set `templedb-agent-alert-poll-interval'"
               templedb-agent-alert-dir))))

;;;###autoload
(define-minor-mode templedb-agent-alerts-mode
  "Notify when a TempleDB agent finishes or gets stuck.

Watches `templedb-agent-alert-dir' for drop-files written by any
TempleDB agent run — including runs this Emacs did not launch — and
delivers each via `templedb-agent-alert-method'.

Enabled automatically the first time an agent buffer opens. Enable it
from your init file to catch alerts from the moment Emacs starts."
  :global t
  :group 'templedb-agent
  :lighter ""
  (if templedb-agent-alerts-mode
      (templedb-agent--alert-watch-start)
    (templedb-agent--alert-watch-stop)))

(defun templedb-agent-alerts-show ()
  "Show the alerts currently on disk, newest first."
  (interactive)
  (let ((alerts (nreverse
                 (delq nil (mapcar #'templedb-agent--alert-read
                                   (templedb-agent--alert-files))))))
    (with-current-buffer (get-buffer-create "*Temple Agent Alerts*")
      (let ((inhibit-read-only t))
        (erase-buffer)
        (insert (format "Alerts in %s  (watch %s)\n\n"
                        templedb-agent-alert-dir
                        (if templedb-agent--alert-watch "active" "inactive")))
        (if (null alerts)
            (insert "No alerts on disk.\n")
          (dolist (a alerts)
            (insert (format "%s  [%s]  %s\n    %s\n\n"
                            (or (alist-get 'created_at a) "?")
                            (or (alist-get 'kind a) "?")
                            (or (alist-get 'title a) "")
                            (string-replace
                             "\n" " · " (or (alist-get 'body a) ""))))))
        (goto-char (point-min)))
      (special-mode)
      (display-buffer (current-buffer)))))

(defun templedb-agent-alerts-clear ()
  "Delete every alert file on disk."
  (interactive)
  (let ((n 0))
    (dolist (path (templedb-agent--alert-files))
      (when (ignore-errors (delete-file path) t) (setq n (1+ n))))
    (templedb-agent--alert-forget-missing)
    (message "Temple Agent: cleared %d alert%s" n (if (= n 1) "" "s"))))

;;;; Notes persistence

(defun templedb-agent--get-section-text (heading)
  "Get the text content of an Org section by HEADING name."
  (save-excursion
    (when-let ((body (templedb-agent--section-body-start
                     (templedb-agent--section-id heading))))
      (goto-char body)
      (let ((start (point))
            (end (templedb-agent--next-section-after (point))))
        (let ((text (string-trim (buffer-substring-no-properties start end))))
          ;; Filter out placeholder text
          (cond
           ((string-match-p "^Set your goal here" text) nil)
           ((string-empty-p text) nil)
           (t text)))))))

(defun templedb-agent--scratch-is-polluted-p (text)
  "Return non-nil if scratch TEXT contains tool-bucket markers.
Real user scratch content shouldn't include :TOOL_ID: property drawers
or `**** RUNNING/DONE/FAILED' tool headings. If we find those, the
buffer got polluted by a rendering bug and we should NOT persist it."
  (and text
       (or (string-match-p ":TOOL_ID:" text)
           (string-match-p "^\\*\\*\\*\\* \\(RUNNING\\|DONE\\|FAILED\\) " text))))

(defcustom templedb-agent-autosave-idle-seconds 3
  "Idle seconds before user-editable sections auto-save to the DB.
Set to nil to disable idle auto-save (Goal/Notes/Scratch will then
only save on explicit `C-c C-s' or on kill-buffer)."
  :type '(choice (const :tag "Disabled" nil) (number :tag "Seconds"))
  :group 'templedb-agent)

(defvar-local templedb-agent--autosave-timer nil
  "Buffer-local idle timer for user-section auto-save.")

(defun templedb-agent-save-user-sections ()
  "Persist Goal, Notes, and Scratch sections to the database.

This is the ONLY code path that writes user-editable sections back to
the DB. It is invoked (a) explicitly by the user via `C-c C-s',
(b) after `templedb-agent-autosave-idle-seconds' of Emacs idle time
when the buffer has been modified, and (c) on `kill-buffer-hook' as a
safety net. Notably, it is NOT called from run-completion event
handlers — that historical coupling let a buggy render silently pollute
the DB (see Scratch pollution incident, 2026-08-28).

Refuses to persist Scratch content that contains tool-bucket markers
\(`:TOOL_ID:' or `**** RUNNING/DONE/FAILED') and logs a warning; that
class of content is always a symptom of a render bug, never user input."
  (interactive)
  (when templedb-agent--session-id
    (let* ((goal (templedb-agent--get-section-text "Goal"))
           (notes (templedb-agent--get-section-text "Notes"))
           (raw-scratch (templedb-agent--get-section-text "Scratch"))
           (scratch (if (templedb-agent--scratch-is-polluted-p raw-scratch)
                        (progn
                          (message "[templedb-agent WARN] Scratch contains tool-bucket markers (%d chars); refusing to persist. Buffer got polluted by a render bug."
                                   (length raw-scratch))
                          nil)
                      raw-scratch)))
      (when (or goal notes scratch)
        (templedb-agent--send
         "notes.set"
         `((session_id . ,templedb-agent--session-id)
           ,@(when goal `((goal . ,goal)))
           ,@(when notes `((notes . ,notes)))
           ,@(when scratch `((scratch . ,scratch))))
         (lambda (_result)
           (when (called-interactively-p 'any)
             (message "Temple Agent: user sections saved."))))))))

;; Keep the old private name as an alias for callers still on the old
;; API. Nothing internal should be calling it anymore, but leave it
;; wired so a stale flake input doesn't crash on a symbol miss.
(defalias 'templedb-agent--save-notes-to-db 'templedb-agent-save-user-sections)

(defun templedb-agent--maybe-autosave (buf)
  "Autosave user sections in BUF if it's a live, modified agent buffer."
  (when (and (buffer-live-p buf)
             (with-current-buffer buf
               (and (buffer-modified-p) templedb-agent--session-id)))
    (with-current-buffer buf
      (templedb-agent-save-user-sections))))

(defun templedb-agent--install-autosave ()
  "Install the buffer-local autosave: idle timer + kill-buffer hook.
Called from `templedb-agent-mode' at buffer setup."
  (when templedb-agent--autosave-timer
    (cancel-timer templedb-agent--autosave-timer)
    (setq templedb-agent--autosave-timer nil))
  (when templedb-agent-autosave-idle-seconds
    (setq templedb-agent--autosave-timer
          (run-with-idle-timer templedb-agent-autosave-idle-seconds t
                               #'templedb-agent--maybe-autosave
                               (current-buffer))))
  (add-hook 'kill-buffer-hook #'templedb-agent--teardown nil t))

(defun templedb-agent--teardown ()
  "Save user sections, then let this buffer's process exit.
On `kill-buffer-hook'. Closing stdin rather than killing lets the server
finish the save first. Killing a buffer mid-run still leaves the run
going, as it always has; the process now exits when the run ends instead
of staying for the life of Emacs. `templedb-agent-close' stops the run."
  (when templedb-agent--autosave-timer
    (cancel-timer templedb-agent--autosave-timer))
  (templedb-agent--stop-timer)
  ;; Never let a failed save make the buffer unkillable.
  (with-demoted-errors "Temple Agent: saving on kill failed: %S"
    (templedb-agent-save-user-sections))
  (let ((proc templedb-agent--process))
    (when (and proc (process-live-p proc))
      (if (and templedb-agent--run-active (not templedb-agent--closing))
          (progn
            (process-put proc 'partial templedb-agent--partial-line)
            ;; `message.send' is answered only after its run, and any
            ;; queued follow-up, is done.
            (process-put proc 'linger
                         (or (mapcar #'car templedb-agent--pending-requests)
                             t)))
        (process-send-eof proc)))))

;;;; Selected files

(defun templedb-agent-add-file (file-path)
  "Add a specific project file to the selected files context.
Prompts with completion from the project file index."
  (interactive
   (let* ((project (if (= (length templedb-agent--projects) 1)
                       (car templedb-agent--projects)
                     (completing-read "Project: " templedb-agent--projects nil t)))
          (files-output (templedb-agent--query-detail
                         (format "SELECT file_path FROM project_files
                                  WHERE project_id=(SELECT id FROM projects WHERE slug='%s')
                                    AND status='active' ORDER BY file_path" project)))
          (files (split-string files-output "\n" t))
          (file (completing-read (format "File (%s): " project) files nil t)))
     (list file)))
  (let ((project (or (car templedb-agent--projects) templedb-agent--project)))
    ;; Add to selected files list
    (let ((existing (assoc project templedb-agent--selected-files)))
      (if existing
          (unless (member file-path (cdr existing))
            (setcdr existing (cons file-path (cdr existing))))
        (push (cons project (list file-path)) templedb-agent--selected-files)))
    ;; Enable selected_files in context config
    (let ((entry (assoc project templedb-agent--context-config)))
      (when entry
        (setf (alist-get 'selected_files (cdr entry)) t)))
    (templedb-agent--render-context-section)
    (message "Added %s to context" file-path)))

;;;; Cleanup and debugging

(defun templedb-agent-close ()
  "Close the current agent session and kill the buffer."
  (interactive)
  (when templedb-agent--session-id
    (templedb-agent--send
     "session.close"
     `((session_id . ,templedb-agent--session-id))
     (lambda (_result) nil)))
  ;; `templedb-agent--teardown' ends the process. Deleting it here made the
  ;; save on `kill-buffer-hook' start another one, which nothing owned.
  (setq templedb-agent--closing t)
  (kill-buffer))

(defun templedb-agent-debug ()
  "Show debug info about the current agent session."
  (interactive)
  (let ((stderr-buf templedb-agent--stderr-buffer)
        (info (list
               (format "Session ID: %s" templedb-agent--session-id)
               (format "Status: %s" templedb-agent--status)
               (format "Provider: %s" templedb-agent--provider)
               (format "Projects: %s" templedb-agent--projects)
               (format "Process: %s"
                       (if (and templedb-agent--process
                                (process-live-p templedb-agent--process))
                           (format "alive (pid %s)"
                                   (process-id templedb-agent--process))
                         "dead"))
               (format "Pending requests: %d"
                       (length templedb-agent--pending-requests))
               (format "Streaming: %s"
                       (if templedb-agent--streaming-marker "yes" "no"))
               (format "Stderr: %s"
                       (if (buffer-live-p templedb-agent--stderr-buffer)
                           (with-current-buffer templedb-agent--stderr-buffer
                             (let ((s (string-trim (buffer-string))))
                               (if (string-empty-p s) "(empty)"
                                 (car (last (split-string s "\n"))))))
                         "(no buffer)")))))
    (message "%s" (mapconcat #'identity info "\n"))
    (with-current-buffer (get-buffer-create "*Temple Agent Debug*")
      (let ((inhibit-read-only t))
        (erase-buffer)
        (dolist (line info) (insert line "\n"))
        (insert "\n--- Stderr ---\n")
        (when (buffer-live-p stderr-buf)
          (insert (with-current-buffer stderr-buf (buffer-string)))))
      (special-mode)
      (display-buffer (current-buffer)))))

(defun templedb-agent-kill-process ()
  "Force-kill the agent process (unstick a frozen session)."
  (interactive)
  (when (and templedb-agent--process (process-live-p templedb-agent--process))
    (kill-process templedb-agent--process)
    (message "Agent process killed"))
  (setq templedb-agent--process nil)
  (templedb-agent--set-now "Process killed (use , r to resume or C-c C-c to send new message)")
  (templedb-agent--set-status "interrupted"))

;; Spacemacs leader keys for this mode are registered by the `templedb'
;; layer at ~/.emacs.d/private/local-layers/templedb/packages.el (both
;; global `SPC a T A ...' and major-mode `, ...' bindings). Keep the two
;; in sync when adding new interactive commands here.

(provide 'templedb-agent)

;;; templedb-agent.el ends here
