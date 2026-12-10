/** Identity Platform (Firebase Auth). Only ever loaded with a dynamic import, so the demo bundle does not carry it. */
import { getApps, initializeApp } from "firebase/app";
import {
  connectAuthEmulator, createUserWithEmailAndPassword, getAuth, getRedirectResult, GoogleAuthProvider, onIdTokenChanged, sendEmailVerification,
  sendPasswordResetEmail, signInWithEmailAndPassword, signInWithPopup, signInWithRedirect, signOut, type Auth, type User,
} from "firebase/auth";

let auth: Auth;
let googleRedirectResult: ReturnType<typeof getRedirectResult> | null = null;

export function init(options: { apiKey: string; authDomain: string; projectId: string; emulator?: string | null }) {
  const fresh = !getApps().length;
  auth = getAuth(getApps()[0] ?? initializeApp({ apiKey: options.apiKey, authDomain: options.authDomain, projectId: options.projectId }));
  // development only (the server refuses it in production): accounts live in the local Firebase Auth emulator
  if (options.emulator && fresh) connectAuthEmulator(auth, options.emulator, { disableWarnings: true });
  auth.useDeviceLanguage();
}

export const onUser = (cb: (user: User | null) => void) => onIdTokenChanged(auth, cb);
/** Firebase must consume the result after a full-page OAuth redirect. Cache it so React StrictMode cannot consume it twice. */
export const completeGoogleRedirect = () => (googleRedirectResult ??= getRedirectResult(auth));
/** Cached until about five minutes before it expires; `force` always fetches a new one. */
export const token = async (force: boolean) => (auth.currentUser ? auth.currentUser.getIdToken(force) : null);
export const email = () => auth.currentUser?.email ?? "";
export const displayName = () => auth.currentUser?.displayName ?? "";

function prefersRedirect() {
  const ua = navigator.userAgent;
  const touchMac = navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1;
  return /Android|iPhone|iPad|iPod|Mobile|CriOS|FxiOS/i.test(ua) || touchMac || window.matchMedia("(display-mode: standalone)").matches;
}

export async function google() {
  const provider = new GoogleAuthProvider();
  provider.setCustomParameters({ prompt: "select_account" }); // let people pick the address they were invited with
  // A popup is blocked by many mobile and in-app browsers. Use Firebase's full-page
  // redirect there, and fall back to it if a desktop browser refuses the popup.
  if (prefersRedirect()) return signInWithRedirect(auth, provider);
  try {
    return await signInWithPopup(auth, provider);
  } catch (error) {
    const code = (error as { code?: string })?.code;
    if (["auth/popup-blocked", "auth/web-storage-unsupported", "auth/operation-not-supported-in-this-environment"].includes(code ?? "")) {
      return signInWithRedirect(auth, provider);
    }
    throw error;
  }
}
export const signIn = (address: string, password: string) => signInWithEmailAndPassword(auth, address, password);
export async function createAccount(address: string, password: string) {
  const cred = await createUserWithEmailAndPassword(auth, address, password);
  await sendEmailVerification(cred.user);
}
export const resetPassword = (address: string) => sendPasswordResetEmail(auth, address);
export async function resendVerification() {
  if (auth.currentUser) await sendEmailVerification(auth.currentUser);
}
/** Re-reads the account and gets a token that carries the new email_verified claim. */
export async function refreshVerification() {
  const u = auth.currentUser;
  if (!u) return false;
  await u.reload();
  await u.getIdToken(true);
  return u.emailVerified;
}
export const logOut = () => signOut(auth);
