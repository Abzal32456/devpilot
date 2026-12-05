export type { components, operations, paths } from "./api";

import type { components } from "./api";

export type User = components["schemas"]["UserOut"];
export type Repo = components["schemas"]["RepoOut"];
export type FileEntry = components["schemas"]["FileOut"];
export type FilesPage = components["schemas"]["FilesPage"];
