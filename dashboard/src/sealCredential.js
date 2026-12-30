import {apiFetch} from "./session.js";

// Use only native Web Crypto on localhost or HTTPS. Never send a cleartext fallback.
function encode(bytes) {
  return btoa(String.fromCharCode(...new Uint8Array(bytes)));
}
function decode(text) {
  return Uint8Array.from(atob(text),ch=>ch.charCodeAt(0));
}
export async function sealCredential(secret,context,signal){
  if(!globalThis.isSecureContext||!globalThis.crypto?.subtle)
    throw new Error("请通过 HTTPS 或本机地址设置凭证。");
  const encoder=new TextEncoder();
  const raw=encoder.encode(secret);
  if(!raw.length||raw.length>4096)throw new Error("密钥长度无效。");
  try{
    const response=await apiFetch("/api/credential-wrap-key",{mode:"same-origin",redirect:"error",cache:"no-store",signal});
    if(!response.ok)throw new Error();
    const {spki}=await response.json();
    const rsa=await crypto.subtle.importKey("spki",decode(spki),{name:"RSA-OAEP",hash:"SHA-256"},false,["wrapKey"]);
    const key=await crypto.subtle.generateKey({name:"AES-GCM",length:256},true,["encrypt"]);
    const iv=crypto.getRandomValues(new Uint8Array(12));
    const aad=encoder.encode(JSON.stringify(context,Object.keys(context).sort()));
    const wrapped=await crypto.subtle.wrapKey("raw",key,rsa,{name:"RSA-OAEP"});
    const ciphertext=await crypto.subtle.encrypt({name:"AES-GCM",iv,additionalData:aad},key,raw);
    return {wrapped:encode(wrapped),iv:encode(iv),ciphertext:encode(ciphertext)};
  }catch{
    throw new Error("凭证加密失败，请刷新后重试。");
  }finally{raw.fill(0)}
}
