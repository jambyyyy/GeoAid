import { mergeResidentStyles } from "../../residentPolish";
import { useState } from "react";
import { View, Text, TouchableOpacity, StyleSheet } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import MobileShell from "../../components/MobileShell";
import StepProgress, { STEPS } from "../../components/StepProgress";
import { BackIcon } from "../../components/icons";
import AccountStep from "./AccountStep";
import HouseholdStep from "./HouseholdStep";
import MembersStep from "./MembersStep";
import VulnerabilityStep from "./VulnerabilityStep";
import { API_BASE } from "../../api";

// Sends a multipart form with XMLHttpRequest. React Native's own FormData
// accepts { uri, name, type } file parts here; the newer fetch() that recent
// Expo versions ship rejects them ("Unsupported FormDataPart implementation").
function postForm(url, form) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.onload = () => {
      let data = {};
      try {
        data = JSON.parse(xhr.responseText);
      } catch (e) {
        // not JSON (e.g. a server error page) -- leave data empty
      }
      resolve({ ok: xhr.status >= 200 && xhr.status < 300, data });
    };
    xhr.onerror = () => reject(new Error("Network request failed"));
    xhr.ontimeout = () => reject(new Error("Network request timed out"));
    xhr.timeout = 60000;
    xhr.send(form); // don't set Content-Type: the multipart boundary is added for you
  });
}

function RegisterScreen({ navigation }) {
  const [stepIndex, setStepIndex] = useState(0);

  // Accumulated state across all 4 steps — sent to the backend as one
  // combined submission once Step 4 is completed.
  const [account, setAccount] = useState(null);
  const [household, setHousehold] = useState(null);
  const [members, setMembers] = useState(null);

  const [submitError, setSubmitError] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);

  const goNext = () => setStepIndex((i) => Math.min(i + 1, STEPS.length - 1));
  const goBack = () => {
    if (stepIndex === 0) {
      navigation.navigate("Login");
    } else {
      setStepIndex((i) => i - 1);
    }
  };

  const handleAccountCreated = (accountData) => {
    setAccount(accountData);
    goNext();
  };

  const handleHouseholdContinue = (householdData) => {
    setHousehold(householdData);
    goNext();
  };

  const handleMembersContinue = (membersData) => {
    setMembers(membersData);
    goNext();
  };

  const handleFinish = async ({ flags, isFourPs }) => {
    setSubmitError("");
    setIsSubmitting(true);

    const payload = {
      mobile_number: account?.mobile_number,
      barangay: household?.barangay,
      purok: household?.purok,
      landmark: household?.landmark,
      gps_lat: household?.gpsLat,
      gps_lng: household?.gpsLng,
      is_four_ps: isFourPs,
      members: members.map((m) => ({
        full_name: m.fullName,
        age: m.age,
        relation: m.relation,
        is_pwd: flags[m.id]?.isPwd || false,
        pwd_detail: flags[m.id]?.pwdDetail || "",
        is_pregnant: flags[m.id]?.isPregnant || false,
        pregnant_detail: flags[m.id]?.pregnantDetail || "",
      })),
    };

    try {
      // Multipart: the registration JSON plus one ID photo per member
      // ("id_photo_<n>" matches the member's position in payload.members).
      // Don't set Content-Type by hand: the multipart boundary is added for you.
      const form = new FormData();
      form.append("payload", JSON.stringify(payload));
      members.forEach((m, index) => {
        if (m.idPhoto) {
          form.append(`id_photo_${index}`, {
            uri: m.idPhoto.uri,
            name: m.idPhoto.fileName || `id_${index}.jpg`,
            type: m.idPhoto.mimeType || "image/jpeg",
          });
        }
      });

      const { ok, data } = await postForm(
        `${API_BASE}/api/resident/register/complete/`,
        form,
      );

      if (!ok) {
        setSubmitError(
          data.message || "Could not finish registration. Please try again.",
        );
        return;
      }

      // Registration is submitted but not yet reviewed by the Purok
      // President — don't sign the resident in yet. Send them to login
      // with a message; login_resident will keep rejecting them with a
      // "pending" status until a Purok President approves the household.
      navigation.navigate("Login", {
        message:
          "Registration submitted! Your household is now pending review by your Purok President. You'll be able to log in once it's approved.",
      });
    } catch (err) {
      console.error(err);
      setSubmitError(
        "Unable to connect to the server. Make sure the Django backend is running.",
      );
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <MobileShell>
      <SafeAreaView style={styles.screen} edges={["top", "bottom"]}>
        <View style={styles.header}>
          <TouchableOpacity
            style={styles.backBtn}
            onPress={goBack}
            accessibilityLabel="Back"
          >
            <BackIcon />
          </TouchableOpacity>
          <View style={styles.headerText}>
            <Text style={styles.title}>Register Household</Text>
            <Text style={styles.subtitle}>
              Step {stepIndex + 1} of {STEPS.length} — {STEPS[stepIndex]} Setup
            </Text>
          </View>
        </View>

        <StepProgress currentIndex={stepIndex} />

        <View style={styles.body}>
          {submitError ? (
            <View style={styles.errorBox}>
              <Text style={styles.errorText}>{submitError}</Text>
            </View>
          ) : null}

          {stepIndex === 0 && <AccountStep onContinue={handleAccountCreated} />}

          {stepIndex === 1 && (
            <HouseholdStep
              initialValue={household}
              onContinue={handleHouseholdContinue}
            />
          )}

          {stepIndex === 2 && (
            <MembersStep
              headName={account?.full_name}
              initialValue={members}
              onContinue={handleMembersContinue}
              onBack={goBack}
            />
          )}

          {stepIndex === 3 && (
            <VulnerabilityStep
              members={members || []}
              onFinish={handleFinish}
              onBack={goBack}
              isSubmitting={isSubmitting}
            />
          )}
        </View>
      </SafeAreaView>
    </MobileShell>
  );
}

const themedStyles = mergeResidentStyles(
  {
    screen: { flex: 1 },
    header: {
      flexDirection: "row",
      alignItems: "center",
      gap: 12,
      paddingHorizontal: 20,
      paddingTop: 8,
    },
    backBtn: {
      padding: 8,
      borderRadius: 8,
      backgroundColor: "#fff",
      borderWidth: 1,
      borderColor: "#e5e7eb",
    },
    title: { fontSize: 17, fontWeight: "700", color: "#0f172a" },
    subtitle: { fontSize: 12, color: "#64748b", marginTop: 2 },
    body: { flex: 1, paddingHorizontal: 20, paddingTop: 8 },
    errorBox: {
      backgroundColor: "#fdecec",
      borderWidth: 1,
      borderColor: "#f5b5b5",
      borderRadius: 8,
      padding: 10,
      marginBottom: 12,
    },
    errorText: { color: "#b42318", fontSize: 13 },
  },
  "register",
);

// Always apply explicit high-contrast styles last, including when residentPolish
// injects screen-wide variants or the device is using a dark system theme.
const styles = StyleSheet.create({
  ...themedStyles,
  screen: { ...themedStyles.screen, backgroundColor: "#F8FAFC" },
  header: { ...themedStyles.header, paddingTop: 10, paddingBottom: 6 },
  headerText: { flex: 1, minWidth: 0 },
  backBtn: {
    ...themedStyles.backBtn,
    backgroundColor: "#FFFFFF",
    borderColor: "#E2E8F0",
    borderRadius: 12,
  },
  title: {
    ...themedStyles.title,
    color: "#0F172A",
    fontSize: 20,
    fontWeight: "700",
  },
  subtitle: {
    ...themedStyles.subtitle,
    color: "#475569",
    fontSize: 13,
    marginTop: 4,
  },
  body: { ...themedStyles.body, paddingTop: 10 },
  errorText: { ...themedStyles.errorText, color: "#B42318" },
});

export default RegisterScreen;
