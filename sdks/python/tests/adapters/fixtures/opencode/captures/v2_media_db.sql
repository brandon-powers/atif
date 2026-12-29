CREATE TABLE `kv` (
          `key` text PRIMARY KEY,
          `value` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        );
INSERT INTO kv VALUES('project.icon.discovery_version', '2', 1798542013903, 1798542013903);
CREATE TABLE `project` (
          `id` text PRIMARY KEY,
          `worktree` text NOT NULL,
          `vcs` text,
          `name` text,
          `icon_url` text,
          `icon_url_override` text,
          `icon_color` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `time_initialized` integer,
          `time_active` integer DEFAULT 0 NOT NULL,
          `time_archived` integer,
          `sandboxes` text NOT NULL,
          `commands` text
        );
INSERT INTO project VALUES('91132f59eecf388991a66ba49b7e1a35470c7210', '/work/opencode/suite/proj', 'git', NULL, NULL, NULL, NULL, 1798542013980, 1798542013980, NULL, 1798542013996, NULL, '[]', NULL);
CREATE TABLE `blob` (
          `hash` text PRIMARY KEY,
          `mime` text NOT NULL,
          `bytes` integer NOT NULL,
          `width` integer,
          `height` integer,
          `data` blob NOT NULL,
          `time_created` integer NOT NULL
        );
INSERT INTO blob VALUES('3fd6e6be528c182d768563a63b65ac5a70d022149a01eeeaaa30396d75f426e0', 'image/png', 73, 4, 4, X'89504e470d0a1a0a0000000d4948445200000004000000040802000000269309290000001049444154789c63f8cfc000470cc47100ae930ff1d05f239e0000000049454e44ae426082', 1798542013903);
CREATE TABLE `session_message` (
          `id` text PRIMARY KEY,
          `session_id` text NOT NULL,
          `type` text NOT NULL,
          `seq` integer NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_session_message_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_message VALUES('msg_2c1753652001U4yBUbwUF95ISx', 'ses_d3e8ac9beffem6p7WeFgINc171', 'user', 4, 1798542014472, 1798542014473, '{"time":{"created":1798542014472},"text":"Read the attached image and say what you see.","files":[{"mime":"image/png","source":{"type":"inline"},"name":"dot.png","uri":"media:3fd6e6be528c182d768563a63b65ac5a70d022149a01eeeaaa30396d75f426e0"}]}');
INSERT INTO session_message VALUES('msg_2c1753820001opju1fmpcC5B2I', 'ses_d3e8ac9beffem6p7WeFgINc171', 'assistant', 7, 1798542014501, 1798542015535, '{"time":{"created":1798542014501,"firstToken":1798542015316,"streamed":1798542015519,"completed":1798542015534},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","end":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","files":[]},"finish":"tool-calls","native":{"responseId":"resp_6b3392bfbe90719bb9224b4e"},"cost":0,"tokens":{"input":185,"output":116,"reasoning":121,"cache":{"read":7156,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c1753c38001SxiRso7516i3mO', 'ses_d3e8ac9beffem6p7WeFgINc171', 'assistant', 19, 1798542015548, 1798542016465, '{"time":{"created":1798542015548,"firstToken":1798542016250,"streamed":1798542016456,"completed":1798542016464},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","end":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","files":[]},"finish":"stop","native":{"responseId":"resp_6b3392c0755043568a6f4293"},"cost":0,"tokens":{"input":383,"output":25,"reasoning":107,"cache":{"read":7284,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c1753fd6001lgzJZNgvbkq9hw', 'ses_d3e8ac9beffem6p7WeFgINc171', 'idle', 27, 1798542016470, 1798542016471, '{"time":{"created":1798542016470},"outcome":"succeeded"}');
CREATE TABLE `session_part` (
          `message_id` text NOT NULL,
          `session_id` text NOT NULL,
          `ordinal` integer NOT NULL,
          `type` text NOT NULL,
          `call_id` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `session_part_pk` PRIMARY KEY(`message_id`, `ordinal`),
          CONSTRAINT `fk_session_part_message_id_session_message_id_fk` FOREIGN KEY (`message_id`) REFERENCES `session_message`(`id`) ON DELETE CASCADE,
          CONSTRAINT `fk_session_part_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_part VALUES('msg_2c1753820001opju1fmpcC5B2I', 'ses_d3e8ac9beffem6p7WeFgINc171', 0, 'reasoning', NULL, 1798542015318, 1798542015351, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b3392bfbe90719bb9224b4e:rs_01a2c17539ee71e2bd005ad988582645","reasoningEncryptedContent":"Q-PaDgEc6iAP44BoStxOvUtvD75Utt1mPKnoLLUpiJ163Yd9sJ7QU_RQIhtSSKyMQWUUefjM3MUPUWQ9S_r5kfYFjLsjGesaWFfIcDtckuGWWCiRfgngE5bn_Z3VEXYln4REhc0J5gXbyFdmuFX6hPEiFdR3xDY3QkemMQyM_PzmCAvhHuzgdo3fPSb59Pyv1TzoFHhLA-tsptpG-Pat2KN6VmNm1QdxoIsnJHpq5Sxq6XZqbfzycUnabrC5lOxGy9mffNnaShfE3XtCPUzduBn1CzCIUh7pWc86ZQX11Kq68b3YGojkr9FyYPq0Ok73GzvLxdarmLumI6OEtS4uuKP7XNAs680GVQrv0MgbN35JJLYCsJjz42e4labt52O4vwmqDv5GC52lkUbdvFmx1Ekd8IwkSW85DASYd5VphRjn-4WImVJe03jflTEmZaBc-N8cCEmrejYcTfEh6pRUMKm0YTM0EGtEaYudL5ePwA3MxdQi7OCFlMGgOfLrN1QKGlez6dEx4tnSW3HUgUDtl-xSBCQl0BjjNHz3d_72Bpr6Fo74FEz_2RQEnBzQ8GsD0PHAN6J54frioB8MpCaQcgU73uX_mHDhrcP6bQsupmWPF0fJyuICSdSqEbZpPxMD2kU3WYq5KCwaK64kMqUsCDfybjTp7fs4PgRo2UVYbIGNpRbKmnmnbLagkrYR7G8-N8yW_hClcqO-99LYA4nJO_2BJYLUKrrEmWsqMmJ6fK-xDJWWpSb4PHeBQnbnQSibOOXNLwT3Faltw6ZSctsUPvgjlaf3NnX2OxoXPQnUKWppPilQNDucGtdc8EPyogTySoHDQ1TlYz-nsY9f9tm1QvcFxqSJeUFHn1vgAdyTy5dFAmF4QmM5sVSc5Dj4ogDc2uTgUvfiLEXLSHLpupIE8L73xdMWIf4UdeNrsSp1HhqZLEoFItP_RjNCjIlPqX8nP1aEaRZN2tb1-Q3IvHRcDVYhsSOOhL2uIOE_i_EXi2eIkyVhaeA2gz5FoYlrAKbuOBcxTfElN4ZhrcDhMMYkFSs1REpLysRU6_uv3uibWommLIwnZQkIwqhQY2SvDYRDADqQh9RMNEncOJVnF8CIFNcC6PCfQ4tWn8VHgaV34QmSPJYbB8DnfiCKbVYz9QmNA_psuHfpCVl-IY-JCUDxQlZSF0En__2TaM-yc4fb4DsSzEdHTDPQk2LZYcj6tNr7ty8ZIzOhvt_eXFjUhbiQ9_ZPAk2JZLHM6CVMFyvGeMGqBQmD_30-tZOIYICDNVFdNulhb8iBjqxPyZX2lOYrzvmrjtOcSWL9YjxSE-klKHQJNqbPfHv386i1qwkEx82u_yYHOPmhIVpAbX28mleravqc3AZxR2e4fo6ohv9fQH7cJe7cCxjRhMCaqZCSNNDgovPHs068NEh_v0MAvw"},"time":{"created":1798542015318,"completed":1798542015351}}');
INSERT INTO session_part VALUES('msg_2c1753820001opju1fmpcC5B2I', 'ses_d3e8ac9beffem6p7WeFgINc171', 1, 'text', NULL, 1798542015354, 1798542015355, '{"type":"text","text":"Looking at your attached image.","native":{"itemId":"rs_01a2c1753aff77ccbe038ea56476ab2f","phase":"commentary"}}');
INSERT INTO session_part VALUES('msg_2c1753820001opju1fmpcC5B2I', 'ses_d3e8ac9beffem6p7WeFgINc171', 2, 'tool', 'call_01a2c1753b17773ab90e1cb8cea62d16', 1798542015376, 1798542015526, '{"type":"tool","id":"call_01a2c1753b17773ab90e1cb8cea62d16","name":"read","executed":false,"native":{"itemId":"fc_01a2c1753b17773ab90e1cb8cea62d16"},"state":{"status":"completed","input":{"path":"/work/opencode/suite/homes/v2.6.7/media/data/opencode/blobs/3fd6e6be528c182d768563a63b65ac5a70d022149a01eeeaaa30396d75f426e0"},"content":[{"type":"text","text":"Image read successfully: /work/opencode/suite/homes/v2.6.7/media/data/opencode/blobs/3fd6e6be528c182d768563a63b65ac5a70d022149a01eeeaaa30396d75f426e0 [image/png]"},{"type":"file","uri":"media:3fd6e6be528c182d768563a63b65ac5a70d022149a01eeeaaa30396d75f426e0","mime":"image/png","name":"/work/opencode/suite/homes/v2.6.7/media/data/opencode/blobs/3fd6e6be528c182d768563a63b65ac5a70d022149a01eeeaaa30396d75f426e0"}],"metadata":{"truncated":false}},"time":{"created":1798542015376,"ran":1798542015516,"completed":1798542015526}}');
INSERT INTO session_part VALUES('msg_2c1753c38001SxiRso7516i3mO', 'ses_d3e8ac9beffem6p7WeFgINc171', 0, 'reasoning', NULL, 1798542016251, 1798542016410, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b3392c0755043568a6f4293:rs_01a2c1753dea74639dad3356e91ef98d","reasoningEncryptedContent":"Q-PaDgFmisBXCIpRF34-cAFV-8NdluwjGi6tAPCrhLgn1vDLs7l-5BTKtZTXNeeBvwyaNCovjyeVc1R765UMfzsGHubvPVua4w_A1oI0BwdfKzRJ3sqZCxHwHKPYbdbuDhtsNk7GOGBBCdSFWTV1noRtNTsfR7PXY4zs6Tj-Zj7CQ2QZyTdMw60CXQucNEcdDhXseTaLY_xbHB-0jZNw6bZGlwTU7vj0bDUbTnPFEj-pufObYjIkSWHVCzI1tU_bKhey3tCMld6hZ-tvdeqCFGsOW6zlIkKHRvnMi6pVjVvlua--_uBz4PoHafkPYxjF8tpgaAhpLkYTs8PbenCIMzyzbp7_o_SgkGbKuU6HH8OkHKY_1Zihb0ekQsHRTjsCLXm8KhcYmey9jjcCVNm53c5x-fti_J_vYhLFtUDzD8j78_7x9MldfNVapQzLcR-QK5ySOJsaHvKyyHAxb07t1PN7WQb3JJwVrW_jYEGzo5aU1Xu7zwYkvGIgnbN2O8HzEqvU7Tja9a4K3-tYLuLvbZ3w2T0E7Nf_Aen-gAJmnQQE0gixhyVh5JHPvIKZGZJgVHuvUYt4k4T1lvSgQXG4jpAg_lr3q--sGSzgehofEiCOJXvxXcieFg2f1TmgWDIKAo4LuxLNkiv5rNRpVe6-oYYLP6yyQdgFvYNI_L_LA026e6peHgciujjnu6VBZiTnxMVeKzR4ezCloFj4mlK9Y5s2j1wmOFlJnr6bEmDh8JrU5QVpG-pPZYeJMUWyr_lvHthmwHvUyhqF4WzQ_Tn8Xrfr3DikMaiFl1VBj6BHSGQ-oXma9IqVI792jQeUODduPD4aY8-se3xaLiVEGT3iLREFKWEbOWB2r6foKWxF4uSPiHKSpkhIvumRy7mI-ep2KK-GKqFFReO0vMXFnSX5Gd2JyfVKNu6xo7rpjgH-jkFPUqEAO3F74oqiQBCmq9nja6nlh36ET8WGXUovq13qkUZnH6N3lhQaeyJXKR6on_ZTPDcpRcRT4GH5lalbnEbPwDps6e2v3j7GdB-cKCvN3PfmEUE2oltuzKFMbwnpvneFaB6_JGoSxw9Pt-Hn0Qw90G1sSHPkWOEKYQkN7MJr5VzF47lb94EqqUP_3NEJ05-omMTe281LoK8XLy9W8nGUfz2_mvvgbDC1ycUMCGs4QHAKFl_xrjnhZCjpSPYCfBYlfR7RWii2xDcFEs5kwfkG1eXi8xd8tf5hdX6-npAwfqniMGoLjDHe2tyJZI265xMWCxfEwpa1roOGFTG18uikCIxAoxRGz7yzJoHqwhXzYauihTFca9SDf5KzqjeOTSAcmKlv_OM2ekafZXSM7oW9FPE6vTWHn0c3Ct-eHwmAkHRY8NqvpQ0jVxRPrpWGSBgPh2gwvOZVdJUvVVgIjqfGPV6Y5wUJSo1kMWh58A"},"time":{"created":1798542016251,"completed":1798542016410}}');
INSERT INTO session_part VALUES('msg_2c1753c38001SxiRso7516i3mO', 'ses_d3e8ac9beffem6p7WeFgINc171', 1, 'text', NULL, 1798542016412, 1798542016445, '{"type":"text","text":"A solid red square filling the entire image, with no text or other detail.","native":{"itemId":"msg_01a2c1753f22723789a476d7c790af40"}}');
CREATE TABLE `session_v2` (
          `id` text PRIMARY KEY,
          `project_id` text NOT NULL,
          `workspace_id` text,
          `parent_id` text,
          `fork_session_id` text,
          `fork_boundary` text,
          `slug` text NOT NULL,
          `directory` text NOT NULL,
          `path` text,
          `title` text,
          `version` text NOT NULL,
          `share_url` text,
          `summary_additions` integer,
          `summary_deletions` integer,
          `summary_files` integer,
          `summary_diffs` text,
          `metadata` text,
          `cost` real DEFAULT 0 NOT NULL,
          `tokens_input` integer DEFAULT 0 NOT NULL,
          `tokens_output` integer DEFAULT 0 NOT NULL,
          `tokens_reasoning` integer DEFAULT 0 NOT NULL,
          `tokens_cache_read` integer DEFAULT 0 NOT NULL,
          `tokens_cache_write` integer DEFAULT 0 NOT NULL,
          `revert` text,
          `permission` text,
          `agent` text,
          `model` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `time_busy` integer,
          `time_idle` integer,
          `time_viewed` integer,
          `idle_outcome` text,
          `time_compacting` integer,
          `time_archived` integer,
          `time_suspended` integer,
          `resume_attempts` integer DEFAULT 0 NOT NULL,
          `doorbell` integer DEFAULT false NOT NULL,
          CONSTRAINT `fk_session_v2_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_v2 VALUES('ses_d3e8ac9beffem6p7WeFgINc171', '91132f59eecf388991a66ba49b7e1a35470c7210', NULL, NULL, NULL, NULL, 'shiny-meadow', '/work/opencode/suite/proj', '', 'Reading attached image', '2.6.7', NULL, NULL, NULL, NULL, NULL, NULL, 0.0, 1020, 151, 306, 14440, 0, NULL, NULL, NULL, '{"id":"muse-ember-1.1-free","providerID":"opencode"}', 1798542014026, 1798542016464, 1798542014459, 1798542016470, NULL, 'succeeded', NULL, NULL, NULL, 0, 0);
