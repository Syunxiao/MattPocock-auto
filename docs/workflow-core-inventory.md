# Workflow and skill source inventory

| Responsibility | Canonical source | Dependency |
|---|---|---|
| Original 40 skills and complete resources | vendor/mattpocock-skills/ | Per-skill upstream tools; fixed MIT provenance |
| Skill identity, status and invocation | config/skills-registry.json | JSON registry + locked file hashes |
| One automatic development entry | skills/auto-development/ | Coding agent and internal procedures |
| Stage progression and handoff validation | workflow/core/workflow-coordinator.py | Python standard library |
| Dispatch lease, execution fencing and recovery | workflow/core/workflow_runtime.py and workflow_recovery.py | Python standard library |
| Canonical project source inventory | workflow/core/development_snapshot.py | All source directories and prompt/config files; excludes runtime/caches |
| Evidence and system verification | workflow/core/capture-*.py and workflow/runner/ | Python/Node standard libraries, real target commands |
| Original policy-preserving host bundles | adapters/generate.mjs | Registry; complete resource folders |
| Automatic-only native event observations | adapters/shared/context.mjs and host adapters | Read-only coordinator lease/binding; no state writes |
| Ownership-preserving install/update/uninstall | scripts/install.mjs | Node standard library |
| Read-only diagnosis and byte-preserving archive | scripts/doctor.mjs and migrate-runtime.mjs | Node/Python/Git versions; no evidence rewriting |

Runtime data lives only under ignored `.auto-development/`. Earlier migration records are archived outside the source workspace. They are not release content, are not silently rewritten into new passing evidence, and are not a dependency of clean-target tests.

Target checks are explicit program/argument arrays. Only configured profile id=lint is lint; missing lint is not_applicable, while syntax checks and behavior tests remain separately recorded. This template's own Node/Python test profile is not an application framework requirement.

Canonical upstream bytes are verified by sync-upstream --check and check-skills. Generated host copies match those bytes except additional host-only UI metadata for the upstream experimental software-factory entry, which lacks an openai.yaml in the pinned tree. The generated metadata preserves its explicit-only policy without changing vendor source.
