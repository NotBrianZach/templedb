-- Migration 156: retire symbol_refs_are_authority_disjoint and its claims
--
-- Migration 155 replaced this check with authority_claims_are_stable and
-- did not clean up after itself — `templedb summary` immediately named
-- the leftover as "1 retired check(s) still in invariant_checks", which
-- is the roster fix working, and also a reminder that a rename owes a
-- cleanup. 155 removed the PREVIOUS rename's debris
-- (commit_hash_case_is_unambiguous) and then created its own.
--
-- 326 invariant_checks rows and 71 claims go. That is a lot of history to
-- delete and the justification is specific rather than tidiness: the
-- check was unsatisfiable. `entities` is UNIQUE(kind, external_ref), so
--
--     GROUP BY external_ref HAVING COUNT(DISTINCT source_authority) > 1
--
-- can never return a row. Every one of those 326 results was `ok` by
-- construction and not by observation, and every one of the 71 claims
-- asserts "invariant symbol_refs_are_authority_disjoint holds" at a
-- revision where nothing was measured.
--
-- Keeping them would leave 71 claims standing on no evidence, which is
-- the exact failure the claims layer exists to prevent — and unlike an
-- ordinary retired check there is no revision at which these were
-- informative, so there is no history being lost. The replacement
-- check's history starts empty and means something.
--
-- The vacuous query itself is kept in the code as
-- _check_symbol_refs_are_authority_disjoint_RETIRED, unreferenced by the
-- roster, because a test asserts it is still blind to a collision the
-- replacement catches. That is the clearest available statement of why
-- the rewrite was needed.

DELETE FROM claim_evidence
 WHERE claim_id IN (
   SELECT id FROM claims
    WHERE statement = 'invariant symbol_refs_are_authority_disjoint holds');

-- Claim entities for the rows about to go. relations cascade from
-- entities, so the scoped-to and rests-on edges follow; doing it here
-- rather than leaving them for `entity prune-orphans --kind Claim` keeps
-- the graph consistent at the end of this migration rather than at the
-- end of someone's next gc run.
DELETE FROM entities
 WHERE kind = 'Claim'
   AND external_ref IN (
     SELECT CAST(id AS TEXT) FROM claims
      WHERE statement = 'invariant symbol_refs_are_authority_disjoint holds');

DELETE FROM claims
 WHERE statement = 'invariant symbol_refs_are_authority_disjoint holds';

DELETE FROM invariant_checks
 WHERE check_name = 'symbol_refs_are_authority_disjoint';
