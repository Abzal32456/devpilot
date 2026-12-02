import NextAuth, { type DefaultSession } from "next-auth";
import GitHub from "next-auth/providers/github";

declare module "next-auth" {
  interface Session {
    user: {
      githubId: string;
      login: string;
    } & DefaultSession["user"];
  }
}

export const { handlers, auth, signIn, signOut } = NextAuth({
  // Reads AUTH_GITHUB_ID / AUTH_GITHUB_SECRET / AUTH_SECRET from the environment.
  // Public repositories only for now: no `repo` scope, and we do not keep the GitHub access token.
  providers: [GitHub({ authorization: { params: { scope: "read:user user:email" } } })],
  session: { strategy: "jwt" },
  pages: { signIn: "/login", error: "/login" },
  callbacks: {
    authorized: ({ auth }) => Boolean(auth?.user),
    jwt({ token, profile }) {
      // `profile` is only present on the initial sign-in.
      if (profile) {
        token.githubId = String(profile.id);
        token.login = typeof profile.login === "string" ? profile.login : undefined;
      }
      return token;
    },
    session({ session, token }) {
      session.user.githubId = typeof token.githubId === "string" ? token.githubId : "";
      session.user.login = typeof token.login === "string" ? token.login : "";
      return session;
    },
  },
});
