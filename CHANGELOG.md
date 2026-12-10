# Changelog

## [0.1.9](https://github.com/dynamite-systems/tina/compare/v0.1.8...v0.1.9) (2026-12-10)


### Features

* **dispatch:** fleet-wide in-flight cap and fair launch order across tracks ([#155](https://github.com/dynamite-systems/tina/issues/155)) ([6c60454](https://github.com/dynamite-systems/tina/commit/6c60454def8354999508129823b6474c0f5441a3))
* **executors:** count in-flight workers once per job per dispatch call, bounded by age ([#153](https://github.com/dynamite-systems/tina/issues/153)) ([fd9578b](https://github.com/dynamite-systems/tina/commit/fd9578bb2037b8f79ddfd7a1e2ea03816d5f0d65))
* **executors:** map tracks to shared worker jobs and pass per-track timeouts ([#154](https://github.com/dynamite-systems/tina/issues/154)) ([80e79d7](https://github.com/dynamite-systems/tina/commit/80e79d75523d205410b35db90ecf563f4005f75d))
* **run:** post_run hook runs after every claimed run ([#152](https://github.com/dynamite-systems/tina/issues/152)) ([3ef0f3e](https://github.com/dynamite-systems/tina/commit/3ef0f3eb2367866477755e31868e05f29b40924b))


### Bug Fixes

* **executors:** retry Cloud Run 500 and 503 on run_job and list_executions ([#156](https://github.com/dynamite-systems/tina/issues/156)) ([84f0e8c](https://github.com/dynamite-systems/tina/commit/84f0e8cae7a5b2b77a8773eb459118381dca6b69))

## [0.1.8](https://github.com/dynamite-systems/tina/compare/v0.1.7...v0.1.8) (2026-12-06)


### Features

* **connector:** the protocol as code, and tina-source-github through it ([#70](https://github.com/dynamite-systems/tina/issues/70)) ([a84b834](https://github.com/dynamite-systems/tina/commit/a84b834a26199c17b486d9a43dc101774b23fa66))
* **dispatch:** dispatch several tracks in one call, with per-track isolation ([#151](https://github.com/dynamite-systems/tina/issues/151)) ([18fe2c2](https://github.com/dynamite-systems/tina/commit/18fe2c2f2499df5f94f59a4ae10078f8d068b1b6))


### Bug Fixes

* **config:** make the track table key authoritative over name ([#138](https://github.com/dynamite-systems/tina/issues/138)) ([2b4d908](https://github.com/dynamite-systems/tina/commit/2b4d9080f853dea0048ebed7152870478e851f5f))
* **config:** reject negative and nonfinite harness retry waits at load ([#139](https://github.com/dynamite-systems/tina/issues/139)) ([9143013](https://github.com/dynamite-systems/tina/commit/9143013eab95c5d1abfc5c6fbe4103a0e06fcef7))
* **config:** validate status and lifecycle labels before query interpolation ([#135](https://github.com/dynamite-systems/tina/issues/135)) ([f64efbe](https://github.com/dynamite-systems/tina/commit/f64efbe8b7f683e8c2f1ab13671667916cfe7a88))
* **dispatch:** consult the governor on sweep tracks ([#127](https://github.com/dynamite-systems/tina/issues/127)) ([daad30b](https://github.com/dynamite-systems/tina/commit/daad30b0c463e37aefa26f292330bde8793b9f76))
* **dispatch:** report the full matched count in dry runs ([#143](https://github.com/dynamite-systems/tina/issues/143)) ([db9201d](https://github.com/dynamite-systems/tina/commit/db9201d40d4272bae319d7fe6c9f853ed2ffcfb4))
* **doctor:** carry fail-closed provenance instead of inferring it from paused-zero ([#144](https://github.com/dynamite-systems/tina/issues/144)) ([8694f3e](https://github.com/dynamite-systems/tina/commit/8694f3e7bb64e25dae7f92aa71510c80a18f3759))
* **executors:** forward library path overrides to spawned workers ([#128](https://github.com/dynamite-systems/tina/issues/128)) ([6f15a24](https://github.com/dynamite-systems/tina/commit/6f15a249d093d1bba22a7d7f1ff57a129ccbb8b9)), closes [#84](https://github.com/dynamite-systems/tina/issues/84)
* **executors:** wrap Cloud Run API failures in ExecutorError ([#129](https://github.com/dynamite-systems/tina/issues/129)) ([6a0f98a](https://github.com/dynamite-systems/tina/commit/6a0f98a2ce6a8d839174dde370dcce45c4a0d4a6))
* **github:** invert a spaced claim label when building status queries ([#131](https://github.com/dynamite-systems/tina/issues/131)) ([6341e68](https://github.com/dynamite-systems/tina/commit/6341e683d7249706409b21d840a8ef31e0b56e73)), closes [#87](https://github.com/dynamite-systems/tina/issues/87)
* **github:** keep an issue's repository in its identity ([#124](https://github.com/dynamite-systems/tina/issues/124)) ([0c6434f](https://github.com/dynamite-systems/tina/commit/0c6434f4da1fc67942139b12a3d36442fb074303))
* **github:** keep credential-refresh failures inside best-effort write-back ([#134](https://github.com/dynamite-systems/tina/issues/134)) ([27543df](https://github.com/dynamite-systems/tina/commit/27543df8d3b1c996e10b25eacafd1e798d6883ab))
* **github:** re-check milestones and reject unchecked eligibility predicates ([#132](https://github.com/dynamite-systems/tina/issues/132)) ([44aad99](https://github.com/dynamite-systems/tina/commit/44aad99ad8c4a9b6ba973930588f5ce503e7595c))
* **harness:** enforce the timeout while relaying harness output ([#121](https://github.com/dynamite-systems/tina/issues/121)) ([b5d365e](https://github.com/dynamite-systems/tina/commit/b5d365e83671f007192f2146f8651a248baa689d))
* **harness:** expose the outcome path to the agent as TINA_OUTCOME_PATH ([#117](https://github.com/dynamite-systems/tina/issues/117)) ([7f83161](https://github.com/dynamite-systems/tina/commit/7f831613b648fb35487be6ae124129295c5e948b))
* **harness:** keep default harness output off Tina's JSON stdout ([#125](https://github.com/dynamite-systems/tina/issues/125)) ([6ea7ced](https://github.com/dynamite-systems/tina/commit/6ea7ced4aea3cd51a36ed96ed1d1049213eb3202)), closes [#80](https://github.com/dynamite-systems/tina/issues/80)
* **jira:** hand back an assignment the claim overwrote ([#123](https://github.com/dynamite-systems/tina/issues/123)) ([1716550](https://github.com/dynamite-systems/tina/commit/17165505d061b96252c6d332a0c2544d91dce4f8))
* **jira:** refuse the in-flight count on claim_transition tracks ([#141](https://github.com/dynamite-systems/tina/issues/141)) ([788c6cd](https://github.com/dynamite-systems/tina/commit/788c6cd9517c423afbb69c6ac728855b8a24047c))
* **local:** surface nonzero worker exits as an executor failure ([#126](https://github.com/dynamite-systems/tina/issues/126)) ([f2b7fc1](https://github.com/dynamite-systems/tina/commit/f2b7fc1a6539a47d79f24129e27c432434d4d67a))
* **query:** exclude Jira labels one clause each so status can invert the claim ([#130](https://github.com/dynamite-systems/tina/issues/130)) ([69eba41](https://github.com/dynamite-systems/tina/commit/69eba41e90652625be0a141c7af37f6802efd2bd)), closes [#86](https://github.com/dynamite-systems/tina/issues/86)
* **run:** record and write back post-claim failures, preflight the skill ([#140](https://github.com/dynamite-systems/tina/issues/140)) ([9fdc797](https://github.com/dynamite-systems/tina/commit/9fdc79790c0d6745a33fb2485969981ad83ec0c3))
* **sources:** follow search pagination and report truncated counts ([#133](https://github.com/dynamite-systems/tina/issues/133)) ([bbfe892](https://github.com/dynamite-systems/tina/commit/bbfe8923632ed7a8a62b7f19d56b28cb1d403ee9))
* **validate:** don't treat URL paths as absolute filesystem references ([#145](https://github.com/dynamite-systems/tina/issues/145)) ([99c7d54](https://github.com/dynamite-systems/tina/commit/99c7d54e9c0a794a2f4c0161aa165499e4f1c73a))
* **validate:** parse skill frontmatter as safe YAML ([#137](https://github.com/dynamite-systems/tina/issues/137)) ([26db8a1](https://github.com/dynamite-systems/tina/commit/26db8a143defd1484e719bf4477050c64b6ab91b))
* **verify:** send credentials only to trusted HTTPS origins ([#122](https://github.com/dynamite-systems/tina/issues/122)) ([b697235](https://github.com/dynamite-systems/tina/commit/b69723541b4273fac1ee95b263fda271aeeca249)), closes [#77](https://github.com/dynamite-systems/tina/issues/77)
* **verify:** translate GitHub Enterprise web links to API resources ([#136](https://github.com/dynamite-systems/tina/issues/136)) ([1b27f50](https://github.com/dynamite-systems/tina/commit/1b27f50aa1de93c59f92d4ba9eec68fdd7107ebd))
* **verify:** treat a failed token refresh as a failed artifact check ([#142](https://github.com/dynamite-systems/tina/issues/142)) ([4fd2f9f](https://github.com/dynamite-systems/tina/commit/4fd2f9f9d93ad8b57346c5a30f3948bba09eb8dc))


### Documentation

* **adr:** connectors are processes; the contract is a protocol ([#69](https://github.com/dynamite-systems/tina/issues/69)) ([46f16fc](https://github.com/dynamite-systems/tina/commit/46f16fc60dfa8b79929fd4631a82fdd08421ece2))

## [0.1.7](https://github.com/dynamite-systems/tina/compare/v0.1.6...v0.1.7) (2026-11-20)


### Features

* allow callers to customize execution boundaries ([#113](https://github.com/dynamite-systems/tina/issues/113)) ([92c5eb3](https://github.com/dynamite-systems/tina/commit/92c5eb340ae4cc93888507159813e12d18e4e1cc))
* **config:** handoff_label hands one ticket to a Jira track (ADR-020) ([#119](https://github.com/dynamite-systems/tina/issues/119)) ([15f2c43](https://github.com/dynamite-systems/tina/commit/15f2c43766fe42b94e3d6c2b747891b27d86e1d0))


### Bug Fixes

* **tests:** clean all adapter environment inputs ([#109](https://github.com/dynamite-systems/tina/issues/109)) ([1fb8d62](https://github.com/dynamite-systems/tina/commit/1fb8d62722bf294f172732e1dc21634aa9e47615))


### Documentation

* **adr:** 020 — a handoff label is a second way into a Jira track ([#118](https://github.com/dynamite-systems/tina/issues/118)) ([dfbf577](https://github.com/dynamite-systems/tina/commit/dfbf577a802a905bde4e5025111be6805ec43101))

## [0.1.6](https://github.com/raiderrobert/tina/compare/v0.1.5...v0.1.6) (2026-10-07)


### Features

* **config:** filters narrow a full Jira query ([a63baf8](https://github.com/raiderrobert/tina/commit/a63baf8ca009c16d146e42db64713732e85f1c14)), closes [#110](https://github.com/raiderrobert/tina/issues/110)

## [0.1.5](https://github.com/raiderrobert/tina/compare/v0.1.4...v0.1.5) (2026-09-08)


### Features

* **github:** GITHUB_TOKEN_COMMAND refreshes a short-lived token on 401 ([#66](https://github.com/raiderrobert/tina/issues/66)) ([b7bd398](https://github.com/raiderrobert/tina/commit/b7bd398cd3f57ac0f2853661d271bf32d6b3b308))


### Bug Fixes

* **github:** a comma-list label qualifier is any-of in the re-check ([#65](https://github.com/raiderrobert/tina/issues/65)) ([e220279](https://github.com/raiderrobert/tina/commit/e2202792800a1ca0cae979e721db8614828ebc62))

## [0.1.4](https://github.com/raiderrobert/tina/compare/v0.1.2...v0.1.4) (2026-09-08)


### Features

* close the remaining gaps to a production factory ([#32](https://github.com/raiderrobert/tina/issues/32) P2–P5) ([#62](https://github.com/raiderrobert/tina/issues/62)) ([5a3ee4a](https://github.com/raiderrobert/tina/commit/5a3ee4aa661ef43aff930d202c940bb1173fcaa2))

## [0.1.2](https://github.com/raiderrobert/tina/compare/v0.1.1...v0.1.2) (2026-08-27)


### Features

* **control:** pause and throttle without a deploy (P0) ([#53](https://github.com/raiderrobert/tina/issues/53)) ([02fdc22](https://github.com/raiderrobert/tina/commit/02fdc226cc085455dae3f09f7b20feec2db0f1ae))
* **prompt:** anchor relative skill references to the skill root ([#56](https://github.com/raiderrobert/tina/issues/56)) ([5d3533d](https://github.com/raiderrobert/tina/commit/5d3533d2989bff72f5670e38abd1ae136ea655f4))
* **tracks:** lifecycle write-back on failure (P1) ([#54](https://github.com/raiderrobert/tina/issues/54)) ([4210253](https://github.com/raiderrobert/tina/commit/4210253a38542ebc13d7b1c614b570719f40d74b))
* **tracks:** per-track model, claim policy, eligibility re-check, and env (P2) ([#55](https://github.com/raiderrobert/tina/issues/55)) ([554bc30](https://github.com/raiderrobert/tina/commit/554bc304eb5f73fdf6134761ae355b400259db2a))
* **tracks:** sweep mode and harness artifact capture (P4) ([#57](https://github.com/raiderrobert/tina/issues/57)) ([2818e36](https://github.com/raiderrobert/tina/commit/2818e36186ed6f9445241c919b14154989f0a1a5))


### Documentation

* extract the demoed track into examples/bug-triage/ ([#31](https://github.com/raiderrobert/tina/issues/31)) ([ba90bb1](https://github.com/raiderrobert/tina/commit/ba90bb180ccf77bbdcfc4aa40744e3a40dc47cb7))

## [0.1.1](https://github.com/raiderrobert/tina/compare/v0.1.0...v0.1.1) (2026-07-30)


### Features

* **cli:** add --dry-run to run ([c190161](https://github.com/raiderrobert/tina/commit/c1901610057f44d6c99f38bcaf108fcc2b2ac5a0)), closes [#19](https://github.com/raiderrobert/tina/issues/19)
* **cli:** add tina status ([30a5fb1](https://github.com/raiderrobert/tina/commit/30a5fb165046b51994056de82a2d50de2fb6460d)), closes [#23](https://github.com/raiderrobert/tina/issues/23)


### Documentation

* install tina-cli from PyPI in the reference Dockerfile ([9cef666](https://github.com/raiderrobert/tina/commit/9cef66688a616f07d7b34d401dbbbcb04aac6108)), closes [#2](https://github.com/raiderrobert/tina/issues/2)
* redo the demo — a 10-bug queue becomes a PR review queue ([#26](https://github.com/raiderrobert/tina/issues/26)) ([1fb98d8](https://github.com/raiderrobert/tina/commit/1fb98d89da1effbd251b471b0f3e2bf2a31506df)), closes [#20](https://github.com/raiderrobert/tina/issues/20)
* say what Tina is for, and correct the release status ([#28](https://github.com/raiderrobert/tina/issues/28)) ([58c609f](https://github.com/raiderrobert/tina/commit/58c609faa793d384aeafbfaffb996afcf2270e18))

## 0.1.0 (2026-07-29)


### Features

* add config, outcome models, and structured logging ([a8ed1b3](https://github.com/raiderrobert/tina/commit/a8ed1b3534cead7888c6440a3572ed4bd17bf850))
* add dispatch and run entrypoints ([76d9681](https://github.com/raiderrobert/tina/commit/76d9681a0c5ce7925f37d547cd1dad021011c4a5))
* add jira and github issue source adapters ([732c4ff](https://github.com/raiderrobert/tina/commit/732c4ff26784b2fdf7d65003b8b6e02f9b20c33e))
* add local and cloudrun executors ([db4388e](https://github.com/raiderrobert/tina/commit/db4388e0e44c8eb112b098bb223acb36f71f3900))
* assemble one-shot prompts and invoke the agent harness ([3e34ea4](https://github.com/raiderrobert/tina/commit/3e34ea4625f71f33e0e7ca7fa6c52d827bc17127))
* **cli:** add --dry-run to dispatch ([04a4847](https://github.com/raiderrobert/tina/commit/04a484783db03049bd52394a02b5bce59ed144c9)), closes [#11](https://github.com/raiderrobert/tina/issues/11)
* **cli:** add a --version flag ([55a2190](https://github.com/raiderrobert/tina/commit/55a2190b5ee4c857d616114fe4e39db1c0a1e9e8)), closes [#4](https://github.com/raiderrobert/tina/issues/4)
* **errors:** carry cause and fix, and render them on stderr ([6c86256](https://github.com/raiderrobert/tina/commit/6c8625684cf57b56700743fc05276c45c98f8ebd)), closes [#10](https://github.com/raiderrobert/tina/issues/10)
* verify declared artifacts exist ([10cf137](https://github.com/raiderrobert/tina/commit/10cf13735d73881863244bcbefb17553eec15ea2))


### Bug Fixes

* **tests:** strip ANSI styling before asserting on help output ([4598322](https://github.com/raiderrobert/tina/commit/459832265b94cc779abe94d117783f41a972b639)), closes [#4](https://github.com/raiderrobert/tina/issues/4)


### Documentation

* add a terminal demo recording to the README ([39a09fa](https://github.com/raiderrobert/tina/commit/39a09fa07dcdbe5c7d84c386e3d83d138c78b4ba)), closes [#15](https://github.com/raiderrobert/tina/issues/15)
* add ADRs for factory architecture decisions ([6999f8b](https://github.com/raiderrobert/tina/commit/6999f8b0ac5348d459a65f7908e65792a6b6ffb3))
* add AGENTS.md with CLAUDE.md symlinked to it ([cd7e2a3](https://github.com/raiderrobert/tina/commit/cd7e2a3511ddd1fcb730da836d160a9ed79177c1)), closes [#8](https://github.com/raiderrobert/tina/issues/8)
* add CONTRIBUTING.md and cross-link it from the README ([0f36362](https://github.com/raiderrobert/tina/commit/0f363620985b38f2b580f802f07827a82e84368d)), closes [#5](https://github.com/raiderrobert/tina/issues/5)
* add project README ([d61dc3d](https://github.com/raiderrobert/tina/commit/d61dc3de74e7c446af026681f10117e475bb2f76))
* align config examples with implemented schema ([f01efa4](https://github.com/raiderrobert/tina/commit/f01efa488d138805536943bd71ac620f2391d691))
* autonomous factory architecture ([94cbfa1](https://github.com/raiderrobert/tina/commit/94cbfa10e5711e48026af0e86e843be714315f91))
* autonomous loop design document ([d38117a](https://github.com/raiderrobert/tina/commit/d38117a6bf7ee0c69daa5de69cabe99912151498))
* correct the type-check command to ty ([71a3c36](https://github.com/raiderrobert/tina/commit/71a3c3632cd53f8da36cf634dbcd94237389e004))
* initial architecture, type reference, and ADRs ([0967ab3](https://github.com/raiderrobert/tina/commit/0967ab3769c04547eecf5c4c98187e6ec14be1a9))
* lead README example with the github bug workflow ([b578c64](https://github.com/raiderrobert/tina/commit/b578c647d0c3578b3a187b24503758b253064606))
* remove Jira/GitHub as baked-in sources and tools ([9cba852](https://github.com/raiderrobert/tina/commit/9cba852d2a63498a981d2b54ba99a05e0224fccb))
* replace toolkit design with autonomous factory architecture ([4147996](https://github.com/raiderrobert/tina/commit/4147996321762257b61d63b81b70659ff28a054c))
* rewrite README to match pi mono repo style ([4121177](https://github.com/raiderrobert/tina/commit/4121177d78ce504fba89ce1c4be49211b2b005d9))
* swap Tina quote ([12a759c](https://github.com/raiderrobert/tina/commit/12a759c3bf8a9f17f6913f519062b8abe474bf89))


### Continuous Integration

* add release automation with release-please and PyPI trusted publishing ([bef3a5d](https://github.com/raiderrobert/tina/commit/bef3a5d1c78605b3b3d1eaffc63b85ffa4ebb150)), closes [#2](https://github.com/raiderrobert/tina/issues/2)
