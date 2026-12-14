package service

import "testing"

func TestMixedControlTotals(t *testing.T) {
	svc := NewNachaService("123456780", "123456780", "Fixture", "Fixture")
	req := GenerateRequest{CompanyID: "1234567890", CompanyName: "Fixture", CompanyDescription: "Test", EffectiveDate: "270104", Entries: []EntryRequest{
		{TransactionCode: 22, RoutingNumber: "123456780", AccountNumber: "100", RecipientName: "Fixture", AmountCents: 105},
		{TransactionCode: 27, RoutingNumber: "123456780", AccountNumber: "101", RecipientName: "Fixture", AmountCents: 202},
	}}
	result, err := svc.Generate(req)
	if err != nil {
		t.Fatal(err)
	}
	if !result.Valid || result.TotalCredits != 105 || result.TotalDebits != 202 {
		t.Fatalf("unexpected totals or errors %d %d %v", result.TotalCredits, result.TotalDebits, result.Errors)
	}
	check, err := svc.Validate(result.File)
	if err != nil || !check.Valid || check.TotalCreds != 105 || check.TotalDebs != 202 {
		t.Fatal("mixed totals failed to round trip", err, check)
	}
}
func TestInvalidEntry(t *testing.T) {
	svc := NewNachaService("123456780", "123456780", "Fixture", "Fixture")
	for _, e := range []EntryRequest{{RoutingNumber: "1"}, {RoutingNumber: "123456780", AmountCents: -1}, {RoutingNumber: "123456780", AmountCents: 10000000000}} {
		if _, err := svc.Generate(GenerateRequest{Entries: []EntryRequest{e}}); err == nil {
			t.Fatal("invalid entry accepted")
		}
	}
}
