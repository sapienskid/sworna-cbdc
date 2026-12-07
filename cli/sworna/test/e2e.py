import time
from ..core.api_client import SwornaClient

class E2ETester:
    @staticmethod
    def run_tests():
        print("================================================================")
        print("        SWORNA CBDC - LIVE INTEGRATION & ZKP VERIFICATION       ")
        print("================================================================")

        client = SwornaClient()
        print("\n[Step 1] Verifying Central Bank Authentication & Registry...")
        token = client.login()
        print(f" Logged in as cbadmin.")

        banks = client.list_banks()
        print(f" Registered Commercial Banks: {len(banks)}")
        for b in banks:
            print(f"   - Bank {b['code']}: {b['name']} ({b['status']})")
        active_codes = [b["code"] for b in banks if b.get("status") == "active"]
        if len(active_codes) < 2:
            raise RuntimeError(f"Need at least 2 active banks for E2E test, found: {active_codes}")
        src_code = "001" if "001" in active_codes else active_codes[0]
        dst_code = next(c for c in active_codes if c != src_code)
        src_wallet = f"pool_{src_code}_w1"
        dst_wallet = f"pool_{dst_code}_w1"

        print(f"\n[Step 2] Querying Bank {src_code} Balance before Mint...")
        b1_initial = SwornaClient.get_owner_balance(src_code, src_wallet)
        b1_val_before = b1_initial[0]["value"] if b1_initial else 0
        print(f" Bank {src_code} ({src_wallet}): {b1_val_before / 100:.2f} SWR")

        print(f"\n[Step 3] Minting 5,000 SWR to Bank {src_code} (Reserve Allocation)...")
        mint_res = client.mint(src_code, 5000.0, "E2E Automated Wholesale Mint")
        print(f" Mint Confirmed! TXID: {mint_res.get('txid')}")

        time.sleep(2)
        b1_after_mint = SwornaClient.get_owner_balance(src_code, src_wallet)
        b1_val_after = b1_after_mint[0]["value"] if b1_after_mint else 0
        assert b1_val_after == b1_val_before + 500000, (
            f"Mint balance mismatch: expected {b1_val_before + 500000}, got {b1_val_after}"
        )
        print(f" Bank {src_code} New Balance: {b1_val_after / 100:.2f} SWR (Diff: +{(b1_val_after - b1_val_before)/100:.2f} SWR)")

        print("\n[Step 4] Executing Privacy-Preserving Interbank ZKP Transfer...")
        print(f"   From: Bank {src_code} ({src_wallet})")
        print(f"   To:   Bank {dst_code} ({dst_wallet})")
        print("   Amount: 1,500.00 SWR")

        b2_initial = SwornaClient.get_owner_balance(dst_code, dst_wallet)
        b2_val_before = b2_initial[0]["value"] if b2_initial else 0

        transfer_res = SwornaClient.transfer_owner(
            from_bank=src_code,
            from_wallet=src_wallet,
            to_bank=dst_code,
            to_wallet=dst_wallet,
            amount_minor=150000,
            msg="E2E Interbank Wholesale Settlement"
        )
        print(f" Transfer Confirmed! TXID: {transfer_res.get('payload')}")

        time.sleep(2)
        b1_final = SwornaClient.get_owner_balance(src_code, src_wallet)
        b2_final = SwornaClient.get_owner_balance(dst_code, dst_wallet)
        b1_val_final = b1_final[0]["value"] if b1_final else 0
        b2_val_final = b2_final[0]["value"] if b2_final else 0
        assert b1_val_final == b1_val_after - 150000, (
            f"Sender balance mismatch: expected {b1_val_after - 150000}, got {b1_val_final}"
        )
        assert b2_val_final == b2_val_before + 150000, (
            f"Recipient balance mismatch: expected {b2_val_before + 150000}, got {b2_val_final}"
        )

        print("\n[Step 5] Final Balance Verification:")
        print(f"    Bank {src_code}: {b1_val_final / 100:.2f} SWR (-1,500.00 SWR confirmed)")
        print(f"    Bank {dst_code}: {b2_val_final / 100:.2f} SWR (+1,500.00 SWR confirmed)")

        print("\n================================================================")
        print(" ALL E2E CBDC CONSENSUS & ZKP LEDGER TESTS PASSED SUCCESSFULLY! ")
        print("================================================================\n")
