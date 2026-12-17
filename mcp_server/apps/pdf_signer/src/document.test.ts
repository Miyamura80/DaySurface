import { describe, expect, it } from "vitest";
import { cssBox, signedNames, type SignerStep } from "./document";

const step = (signed_by: string | null): SignerStep =>
  ({ signed_by, status: signed_by ? "signed" : "pending" }) as SignerStep;

describe("signedNames", () => {
  it("names both signers even when they share a full name", () => {
    expect(signedNames([step("Sam Lee"), step(null)], "Sam Lee")).toEqual(["Sam Lee", "Sam Lee"]);
  });

  it("does not repeat the last signer once every step is signed", () => {
    expect(signedNames([step("A"), step("B")], "B")).toEqual(["A", "B"]);
  });

  it("names a lone signer from the sign result", () => {
    expect(signedNames([], "A")).toEqual(["A"]);
  });
});

describe("cssBox", () => {
  it("flips y on an unrotated page", () => {
    // scale 2, page height 100: y' = (100 - y) * 2
    const page = { transform: [2, 0, 0, -2, 0, 200] };
    expect(cssBox(page, [10, 20, 30, 50])).toEqual({ left: 20, top: 100, width: 40, height: 60 });
  });

  it("follows a 90-degree rotation", () => {
    // pdf.js transform for rotate 90 at scale 1: x' = y, y' = x
    const page = { transform: [0, 1, 1, 0, 0, 0] };
    expect(cssBox(page, [10, 20, 30, 50])).toEqual({ left: 20, top: 10, width: 30, height: 20 });
  });
});
